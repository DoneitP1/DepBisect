"""Fresh venv and isolated working directory per candidate (not security sandbox)."""
from collections.abc import Mapping, Set
import json
import math
from numbers import Real
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
from time import monotonic
import venv
from .core import Outcome, apply

EXCLUDED = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".env",
            ".env.local", ".env.production", "node_modules", ".mypy_cache", ".tox",
            ".ssh", ".aws", ".npmrc", ".pypirc", "dist", "build"}


def _excluded_project_dirs(project, directories):
    """Validate lexical project-relative directory paths, without following aliases."""
    excluded = set()
    for value in directories:
        path = pathlib.Path(value)
        message = "--exclude-dir must name an existing relative directory inside --project (not a symlink or junction)"
        if not path.parts or path.anchor or ".." in path.parts:
            raise ValueError(message)
        target = project
        for name in path.parts:
            target = target / name
            try:
                info = target.lstat()
            except (OSError, ValueError) as exc:
                raise ValueError(message) from exc
            if (not stat.S_ISDIR(info.st_mode) or
                    getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError(message)
        # Reject alternate spellings that the filesystem resolves to another
        # lexical entry (for example Windows short names or trailing dots).
        try:
            resolved = target.resolve(strict=True)
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError(message) from exc
        if resolved != target or not resolved.is_relative_to(project):
            raise ValueError(message)
        excluded.add(target)
    return frozenset(excluded)


def copy_project(source, destination, *, wheelhouse=None, temporary_root=None, exclude_dirs=()):
    # No symlinks, no known private/build directories; copy only source selected by caller.
    def ignore(directory, names):
        parent = pathlib.Path(directory)
        ignored = {n for n in names if n in EXCLUDED or n.startswith(".env.") or
                   (parent / n).is_symlink() or (parent / n) in exclude_dirs}
        # Runner resolves both paths. Prune only this child, never another directory of the same name.
        if wheelhouse is not None and parent == wheelhouse.parent:
            ignored.add(wheelhouse.name)
        # TMPDIR can be inside the selected project; never copy this probe's
        # own temporary directory into itself.
        if temporary_root is not None and parent == temporary_root.parent:
            ignored.add(temporary_root.name)
        return ignored
    shutil.copytree(source, destination, ignore=ignore)


_PYTHON_INFO = """\
import json, platform, sys, venv
try:
    import ensurepip
except ImportError:
    has_ensurepip = False
else:
    has_ensurepip = True
print(json.dumps([sys.version_info[:4], platform.python_version(),
                  platform.python_implementation(), platform.system(), platform.machine(),
                  has_ensurepip]))
"""



def _validate_temp_root(temp_root, project=None, wheelhouse=None):
    """Validate an explicit writable directory for disposable probe subdirectories."""
    if temp_root is None:
        return None
    message = "--temp-root must point to an existing writable directory"
    try:
        resolved = pathlib.Path(temp_root).resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(message) from exc
    if not resolved.is_dir():
        raise ValueError(message)
    if project is not None and (resolved == project or resolved.is_relative_to(project)):
        raise ValueError("--temp-root cannot be inside --project")
    if wheelhouse is not None and (
        resolved == wheelhouse
        or resolved.is_relative_to(wheelhouse)
        or wheelhouse.is_relative_to(resolved)
    ):
        raise ValueError("--temp-root cannot overlap --wheelhouse")
    try:
        with tempfile.TemporaryDirectory(prefix="depbisect-check-", dir=resolved):
            pass
    except OSError as exc:
        raise ValueError(message) from exc
    return resolved


def _environment(root, home):
    env = {"PATH": os.defpath, "HOME": str(home), "USERPROFILE": str(home),
           "PIP_CONFIG_FILE": os.devnull, "PIP_DISABLE_PIP_VERSION_CHECK": "1",
           "PIP_NO_INPUT": "1", "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
           "TMPDIR": str(root), "TMP": str(root), "TEMP": str(root)}
    for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def inspect_python(path, timeout, *, temp_root=None):
    """Inspect a trusted local Python once, without searching PATH or echoing its output."""
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("--python must point to a local Python executable")
    validated_temp_root = _validate_temp_root(temp_root)
    try:
        with tempfile.TemporaryDirectory(prefix="depbisect-python-", dir=validated_temp_root) as root:
            result = subprocess.run(
                [str(path), "-I", "-B", "-S", "-c", _PYTHON_INFO],
                cwd=root, env=_environment(root, root), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=True,
            )
        info, version, implementation, system, machine, has_ensurepip = json.loads(result.stdout)
        major, minor, micro, level = info
        if (not all(type(n) is int for n in (major, minor, micro))
                or not all(isinstance(s, str) for s in (level, version, implementation, system, machine))
                or type(has_ensurepip) is not bool):
            raise ValueError
    except subprocess.TimeoutExpired:
        raise ValueError("--python interpreter check timed out") from None
    except (OSError, subprocess.SubprocessError, TypeError, ValueError):
        raise ValueError("--python must point to a working Python interpreter with venv") from None
    # Every probe installs pip into its fresh environment with this module.
    if not has_ensurepip:
        raise ValueError("--python interpreter has no ensurepip module, so its environments would have no pip; "
                         "install it (python3-venv on Debian and Ubuntu) or select another interpreter")
    return tuple(info), {
        "python_version": version, "python_implementation": implementation,
        "os": system, "architecture": machine,
    }


class ProbeResult(tuple):
    """Keep the (outcome, reason) pair for callers that unpack or compare it."""

    def __new__(cls, outcome, reason, phase, reason_code, phase_seconds=None):
        result = super().__new__(cls, (outcome, reason))
        result.phase = phase
        result.reason_code = reason_code
        # How long each phase the probe reached took.
        result.phase_seconds = {} if phase_seconds is None else phase_seconds
        return result

    def __getnewargs__(self):
        return (*self, self.phase, self.reason_code)


class _SearchTimeExpired(Exception):
    pass


class _PhaseTimer:
    """Time consecutive phases. A phase that times out or fails keeps the time it took."""

    def __init__(self):
        self.seconds = {}
        self._phase = None

    def start(self, phase):
        self.stop()
        self._phase, self._started = phase, monotonic()
        return phase

    def stop(self):
        if self._phase is not None:
            self.seconds[self._phase] = monotonic() - self._started
            self._phase = None

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.stop()


class ExitCodePolicy:
    """Classify only test subprocess exit codes, never infrastructure results."""

    def __init__(self, passed=(0,), failed=(1,)):
        self.passed = frozenset(passed)
        self.failed = frozenset(failed)
        if (not self.passed or not self.failed or
                any(type(c) is not int or not 0 <= c <= 255
                    for c in self.passed | self.failed)):
            raise ValueError("exit code sets must be nonempty and contain integers from 0 to 255")
        if self.passed & self.failed:
            raise ValueError("pass and fail exit code sets must be disjoint")

    def classify(self, code):
        if code in self.passed:
            return Outcome.PASS, f"test exit {code}", "test_passed"
        if code in self.failed:
            return Outcome.FAIL, f"test exit {code}", "test_failed"
        if self.passed == {0} and self.failed == {1}:
            reason = f"test exit {code} (expected 0 or 1)"
        else:
            expected = ", ".join(str(c) for c in sorted(self.passed | self.failed))
            reason = f"test exit {code} (expected one of {expected})"
        return Outcome.UNKNOWN, reason, "unexpected_exit"

    def metadata(self):
        return {"pass_codes": sorted(self.passed), "fail_codes": sorted(self.failed)}


class Runner:
    def __init__(self, good, project, wheelhouse, command, timeout, allow_index=False,
                 *, project_subdir=None, python=None, deadline=None, exclude_dirs=(), exit_policy=None,
                 temp_root=None):
        if isinstance(command, (str, bytes, bytearray, Mapping, Set)):
            raise ValueError("command must be a nonempty argument sequence")
        try:
            argv = list(command)
        except TypeError:
            raise ValueError("command must be a nonempty argument sequence") from None
        if not argv:
            raise ValueError("command must be a nonempty argument sequence")
        try:
            args = [os.fspath(arg) for arg in argv]
        except TypeError:
            raise ValueError("command arguments must be strings, bytes or paths") from None
        if not args[0]:
            raise ValueError("command must have a nonempty executable")
        if any((b"\0" if isinstance(arg, bytes) else "\0") in arg for arg in args):
            raise ValueError("command arguments must not contain null bytes")
        if os.name == "nt":
            # Windows subprocess arguments must be representable as filesystem text.
            try:
                for arg in args:
                    os.fsdecode(arg)
            except UnicodeError:
                raise ValueError("command arguments must be decodable on Windows") from None
        try:
            valid_timeout = (not isinstance(timeout, bool) and isinstance(timeout, Real)
                             and math.isfinite(timeout) and timeout > 0)
        except OverflowError:
            valid_timeout = False
        if not valid_timeout:
            raise ValueError("timeout must be a finite number > 0")

        self.python = python
        self.good = good
        self.project = project.resolve()
        self.wheelhouse = wheelhouse.resolve() if wheelhouse else None
        self.command = argv
        self.timeout = timeout
        self.allow_index = allow_index
        self.project_subdir = project_subdir
        self.deadline = deadline
        self.exit_policy = exit_policy if exit_policy is not None else ExitCodePolicy()
        self.exclude_dirs = _excluded_project_dirs(self.project, exclude_dirs)
        self.temp_root = _validate_temp_root(temp_root, self.project, self.wheelhouse)
        test_cwd = self._test_cwd(self.project)
        if any(test_cwd.is_relative_to(path) for path in self.exclude_dirs):
            raise ValueError("--project-subdir cannot be inside an --exclude-dir directory")

    def _test_cwd(self, project):
        if self.project_subdir is None:
            return project
        subdir = pathlib.Path(self.project_subdir)
        message = "--project-subdir must be a relative directory in the project copy"
        if not self.project_subdir or subdir.anchor:
            raise ValueError(message)
        try:
            target = (project / subdir).resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError(message) from exc
        if not target.is_relative_to(project.resolve()) or not target.is_dir():
            raise ValueError(message)
        return target

    def __call__(self, changes):
        timer = _PhaseTimer()
        result = self._probe(apply(self.good, changes), timer)
        timer.stop()
        return ProbeResult(*result, result.phase, result.reason_code, timer.seconds)

    def _probe(self, pins, timer):
        phase = timer.start("setup")
        budget_timeout = False

        def remaining():
            if self.deadline is None:
                return None
            time_left = self.deadline.remaining()
            if time_left <= 0:
                raise _SearchTimeExpired
            return time_left

        try:
            remaining()
            # The timer stops before the directory is removed.
            with tempfile.TemporaryDirectory(prefix="depbisect-", dir=self.temp_root) as root, timer:
                root = pathlib.Path(root).resolve()
                work = root / "project"
                copy_project(self.project, work, wheelhouse=self.wheelhouse, temporary_root=root,
                             exclude_dirs=self.exclude_dirs)
                remaining()
                # The copy can omit directories that exist in the checkout.
                test_cwd = self._test_cwd(work)
                home = root / "home"
                home.mkdir()
                venv_dir = root / "venv"
                env = _environment(root, home)

                def run(args, *, cwd=work, deadline_only=False):
                    nonlocal budget_timeout
                    time_left = remaining()
                    budget_timeout = time_left is not None and (deadline_only or time_left <= self.timeout)
                    timeout = time_left if budget_timeout else self.timeout
                    # Nobody can answer a prompt in an unattended probe, so it gets EOF.
                    code = subprocess.run(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                          timeout=timeout, check=False).returncode
                    remaining()
                    return code

                # Preserve selected Python and its existing per-phase timeout.
                # For the default Python, only an opt-in deadline replaces
                # in-process EnvBuilder with bounded venv subprocess creation.
                if self.python is None and self.deadline is None:
                    venv.EnvBuilder(with_pip=True, symlinks=os.name != "nt").create(venv_dir)
                else:
                    executable = self.python if self.python is not None else sys.executable
                    if run([str(executable), "-I", "-m", "venv",
                            "--copies" if os.name == "nt" else "--symlinks",
                            str(venv_dir)], cwd=root, deadline_only=self.python is None):
                        return ProbeResult(Outcome.UNKNOWN, "environment setup failed",
                                           phase, "subprocess_error")
                bindir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
                python = bindir / ("python.exe" if os.name == "nt" else "python")
                env["PATH"] = str(bindir) + os.pathsep + os.defpath
                env["VIRTUAL_ENV"] = str(venv_dir)
                req = root / "pins.txt"
                req.write_text("".join(f"{n}=={v}\n" for n, v in sorted(pins.items())))
                if pins:
                    install = [str(python), "-m", "pip", "install", "--no-deps",
                               "--only-binary=:all:", "--no-input", "-r", str(req)]
                    if not self.allow_index:
                        install += ["--no-index"]
                    if self.wheelhouse:
                        install += ["--find-links", str(self.wheelhouse)]
                    phase = timer.start("install")
                    if run(install):
                        return ProbeResult(Outcome.UNKNOWN, "package installation failed",
                                           phase, "install_failed")
                phase = timer.start("dependency_check")
                if run([str(python), "-m", "pip", "check"]):
                    return ProbeResult(Outcome.UNKNOWN, "dependency constraints are inconsistent",
                                       phase, "inconsistent_dependencies")
                command = [str(python) if self.command[0] in ("python", "python3") else self.command[0],
                           *self.command[1:]]
                # Windows resolves a relative executable from the caller, ignoring cwd.
                if os.name == "nt":
                    executable = os.fsdecode(command[0])
                    if os.path.dirname(executable) and not pathlib.PureWindowsPath(executable).anchor:
                        command[0] = str(test_cwd / executable)
                phase = timer.start("test")
                try:
                    code = run(command, cwd=test_cwd)
                except FileNotFoundError as exc:
                    # Subprocess startup can also raise ENOENT for a missing cwd.
                    # Preserve the generic I/O error for that case.
                    if (exc.filename is not None
                            and pathlib.Path(os.fsdecode(exc.filename)) == test_cwd):
                        raise
                    return ProbeResult(Outcome.UNKNOWN, "test command executable not found",
                                       phase, "test_command_not_found")
                outcome, reason, code_name = self.exit_policy.classify(code)
                return ProbeResult(outcome, reason, phase, code_name)
        except _SearchTimeExpired:
            return ProbeResult(Outcome.UNKNOWN, "search time budget exhausted", phase,
                               "time_budget_exhausted")
        except subprocess.TimeoutExpired:
            if budget_timeout:
                return ProbeResult(Outcome.UNKNOWN, "search time budget exhausted", phase,
                                   "time_budget_exhausted")
            label = {"setup": "environment setup", "install": "package installation",
                     "dependency_check": "dependency check", "test": "test command"}[phase]
            return ProbeResult(Outcome.UNKNOWN, f"{label} timed out", phase, "timeout")
        except (OSError, subprocess.SubprocessError) as exc:
            code = "os_error" if isinstance(exc, OSError) else "subprocess_error"
            return ProbeResult(Outcome.UNKNOWN, type(exc).__name__, phase, code)

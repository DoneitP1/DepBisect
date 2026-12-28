"""Fresh venv and isolated working directory per candidate (not security sandbox)."""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
from time import monotonic
import venv
from .core import Outcome, apply

EXCLUDED = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".env",
            ".env.local", ".env.production", "node_modules", ".mypy_cache", ".tox",
            ".ssh", ".aws", ".npmrc", ".pypirc", "dist", "build"}
def resolve_excluded(project, directory):
    """Return the real path of a directory to leave out of the project copies."""
    if directory.is_absolute() or directory.drive or directory.root or ".." in directory.parts:
        raise ValueError(f"excluded directory must be relative to the project: {directory}")
    project = project.resolve()
    target = (project / directory).resolve()
    if target == project or not target.is_relative_to(project):
        raise ValueError(f"excluded directory must be inside the project: {directory}")
    if not target.is_dir():
        raise ValueError(f"excluded directory does not exist in the project: {directory}")
    return target

def copy_project(source, destination, *, wheelhouse=None, excluded=()):
    # No symlinks, no known private/build directories; copy only source selected by caller.
    def ignore(directory, names):
        parent = pathlib.Path(directory)
        ignored = {n for n in names if n in EXCLUDED or n.startswith(".env.") or
                   (parent / n).is_symlink()}
        # Runner resolves both paths. Prune only this child, never another directory of the same name.
        if wheelhouse is not None and parent == wheelhouse.parent:
            ignored.add(wheelhouse.name)
        ignored.update(n for n in names if parent / n in excluded)
        return ignored
    shutil.copytree(source, destination, ignore=ignore)


_PYTHON_INFO = """\
import json, platform, sys, venv
print(json.dumps([sys.version_info[:4], platform.python_version(),
                  platform.python_implementation(), platform.system(), platform.machine()]))
"""


def _environment(root, home):
    env = {"PATH": os.defpath, "HOME": str(home), "USERPROFILE": str(home),
           "PIP_CONFIG_FILE": os.devnull, "PIP_DISABLE_PIP_VERSION_CHECK": "1",
           "PIP_NO_INPUT": "1", "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
           "TMPDIR": str(root), "TMP": str(root), "TEMP": str(root)}
    for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def inspect_python(path, timeout):
    """Inspect a trusted local Python once, without searching PATH or echoing its output."""
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("--python must point to a local Python executable")
    try:
        with tempfile.TemporaryDirectory(prefix="depbisect-python-") as root:
            result = subprocess.run(
                [str(path), "-I", "-B", "-S", "-c", _PYTHON_INFO],
                cwd=root, env=_environment(root, root), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=True,
            )
        info, version, implementation, system, machine = json.loads(result.stdout)
        major, minor, micro, level = info
        if (not all(type(n) is int for n in (major, minor, micro))
                or not all(isinstance(s, str) for s in (level, version, implementation, system, machine))):
            raise ValueError
    except subprocess.TimeoutExpired:
        raise ValueError("--python interpreter check timed out") from None
    except (OSError, subprocess.SubprocessError, TypeError, ValueError):
        raise ValueError("--python must point to a working Python interpreter with venv") from None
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


class Runner:
    def __init__(self, good, project, wheelhouse, command, timeout, allow_index=False,
                 *, project_subdir=None, python=None, deadline=None, exclude_dirs=()):
        self.python = python
        self.good = good
        self.project = project.resolve()
        self.wheelhouse = wheelhouse.resolve() if wheelhouse else None
        self.command = command
        self.timeout = timeout
        self.allow_index = allow_index
        self.project_subdir = project_subdir
        self.deadline = deadline
        self.excluded = frozenset(resolve_excluded(self.project, d) for d in exclude_dirs)
        self._test_cwd(self.project)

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
            with tempfile.TemporaryDirectory(prefix="depbisect-") as root, timer:
                root = pathlib.Path(root)
                work = root / "project"
                copy_project(self.project, work, wheelhouse=self.wheelhouse, excluded=self.excluded)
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
                    code = subprocess.run(args, cwd=cwd, env=env,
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
                if (
                    os.name == "nt"
                    and self.project_subdir is not None
                    and os.path.dirname(command[0])
                    and not pathlib.Path(command[0]).anchor
                ):
                    command[0] = str(test_cwd / command[0])
                phase = timer.start("test")
                code = run(command, cwd=test_cwd)
                if code == 0:
                    return ProbeResult(Outcome.PASS, "test exit 0", phase, "test_passed")
                if code == 1:
                    return ProbeResult(Outcome.FAIL, "test exit 1", phase, "test_failed")
                return ProbeResult(Outcome.UNKNOWN, f"test exit {code} (expected 0 or 1)",
                                   phase, "unexpected_exit")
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

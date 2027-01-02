"""Read a deliberately small, fail-closed subset of uv's universal lockfile."""
from collections import deque
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re
import sys
from urllib.parse import unquote, urlsplit

from .core import DIST_NAME, PIN, Change, canonical, pep440_key, read_pins

try:
    import tomllib
except ImportError:  # Python 3.10 remains supported for flat snapshots.
    tomllib = None

_BOUND = re.compile(r"(>=|<)\s*([0-9]+)\.([0-9]+)(?:\.([0-9]+))?")
_WHEEL_BUILD_TAG = re.compile(r"[0-9][A-Za-z0-9_]*")
_PYPI = "https://pypi.org/simple"
INPUT_FORMATS = ("auto", "flat", "uv")


def _wheel_matches_package(basename: str, name: str, version_key) -> bool:
    """Validate decoded wheel basename distribution and PEP 440 version without touching artifacts."""
    if "/" in basename or not basename.endswith(".whl"):
        return False
    parts = basename[:-4].split("-")
    if len(parts) == 5:
        dist_part, ver_part, build_part = parts[0], parts[1], None
    elif len(parts) == 6:
        dist_part, ver_part, build_part = parts[0], parts[1], parts[2]
    else:
        return False
    if build_part is not None and not _WHEEL_BUILD_TAG.fullmatch(build_part):
        return False
    if not DIST_NAME.fullmatch(dist_part) or canonical(dist_part) != name:
        return False
    wheel_version = pep440_key(ver_part)
    return wheel_version is not None and wheel_version == version_key


@dataclass(frozen=True)
class DetailedChange(Change):
    before_role: str
    after_role: str

    def __str__(self):
        return f"{super().__str__()} [{self.before_role} -> {self.after_role}]"


@dataclass(frozen=True)
class EdgeChange:
    parent: str
    child: str
    change: str

    def __str__(self):
        sign = "+" if self.change == "added" else "-"
        return f"{sign} {self.parent} -> {self.child}"


@dataclass(frozen=True)
class Snapshot:
    pins: dict[str, str]
    format: str
    root_project: str | None = None
    requires_python: str | None = None
    lower_python: tuple[int, int, int] | None = None
    upper_python: tuple[int, int, int] | None = None
    direct_dependencies: frozenset[str] | None = None
    _graph: dict[str, list[str]] | None = field(default=None, repr=False, compare=False)
    wheel_hashes: dict[str, tuple[tuple[str, str], ...]] | None = field(
        default=None, repr=False, compare=False
    )

    def role(self, name: str) -> str:
        if name not in self.pins:
            return "absent"
        if self.direct_dependencies is None:
            return "unknown"
        return "direct" if name in self.direct_dependencies else "transitive"

    def dependency_paths(self, name: str):
        """Yield one shortest path through each parent reachable without the target."""
        if self._graph is None or self.root_project is None:
            raise ValueError("dependency paths require a uv lock")
        if not DIST_NAME.fullmatch(name):
            raise ValueError("expected a package name")
        target = canonical(name)
        if target not in self.pins:
            raise ValueError(f"{target} is not a dependency in this lock")

        # Visit each parent once. Never expand the target back into a cycle.
        pending = deque([self.root_project])
        previous = {self.root_project: None}
        while pending:
            parent = pending.popleft()
            for child in sorted(self._graph[parent]):
                if child == target:
                    path = [target]
                    node = parent
                    while node is not None:
                        path.append(node)
                        node = previous[node]
                    yield path[::-1]
                elif child not in previous:
                    previous[child] = parent
                    pending.append(child)

    def _edges(self) -> set[tuple[str, str]]:
        if self.format != "uv" or self._graph is None:
            raise ValueError("dependency edge comparison requires two uv locks")
        # The reader already normalized both endpoints. Enumerate each
        # adjacency list once, even if the graph contains cycles.
        return {(parent, child) for parent, children in self._graph.items() for child in children}

    def edge_diff(self, other: "Snapshot") -> tuple[EdgeChange, ...]:
        """Compare direct relationships, including the virtual project's dependencies."""
        before, after = self._edges(), other._edges()
        return tuple(
            EdgeChange(parent, child, "added" if (parent, child) in after else "removed")
            for parent, child in sorted(before ^ after)
        )

    def detailed_diff(self, other: "Snapshot") -> tuple[DetailedChange, ...]:
        """Include role-only changes when both snapshots have a dependency graph."""
        compare_roles = self.direct_dependencies is not None and other.direct_dependencies is not None
        changes = []
        for name in sorted(self.pins.keys() | other.pins.keys()):
            before, after = self.pins.get(name), other.pins.get(name)
            before_role, after_role = self.role(name), other.role(name)
            if before != after or (compare_roles and before_role != after_role):
                changes.append(DetailedChange(name, before, after, before_role, after_role))
        return tuple(changes)

    def metadata(self) -> dict:
        return {
            "format": self.format,
            "packages": len(self.pins),
            "root_project": self.root_project,
            "requires_python": self.requires_python,
        }


def read_snapshot(path: Path, *, input_format: str = "auto") -> Snapshot:
    """Read flat pins or a uv lock, detecting by suffix only in auto mode."""
    return read_snapshot_with_hash(path, input_format=input_format)[0]


def _snapshot_format(path: Path, input_format: str):
    if input_format not in INPUT_FORMATS:
        raise ValueError("input format must be auto, flat or uv")
    chosen = ("uv" if path.suffix.lower() == ".lock" else "flat") if input_format == "auto" else input_format
    if chosen == "uv" and tomllib is None:
        raise ValueError("uv.lock parsing requires Python 3.11+; flat pins work on 3.10")
    return chosen


def read_snapshot_with_hash(path: Path, *, input_format: str = "auto") -> tuple[Snapshot, str]:
    """Parse and hash the same bytes, even if the file changes during a probe."""
    chosen = _snapshot_format(path, input_format)
    return _decode_snapshot(path.read_bytes(), path, chosen)


def _decode_snapshot(data: bytes, source: Path, input_format: str) -> tuple[Snapshot, str]:
    """Parse raw data from a file or stream, keeping the digest byte-exact."""
    chosen = _snapshot_format(source, input_format)
    digest = hashlib.sha256(data).hexdigest()
    if chosen == "flat":
        return Snapshot(read_pins(source, data=data), "flat"), digest
    try:
        value = tomllib.loads(data.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        # Avoid leaking arbitrary potentially private TOML content in diagnostics.
        raise ValueError(f"{source.name}: invalid uv TOML") from exc
    return _parse_uv(value, source.name), digest


def _parse_uv(data: dict, filename: str) -> Snapshot:
    def reject(message):
        raise ValueError(f"{filename}: {message}; export explicit flat platform pins instead")

    def keys_only(obj, allowed, label):
        if not isinstance(obj, dict):
            reject(f"{label} must be a table")
        if set(obj) - allowed:
            reject(f"{label} contains unsupported fields")

    def dependencies(entries, label):
        if not isinstance(entries, list):
            reject(f"{label} must be an array")
        names = []
        for entry in entries:
            # Markers, explicit versions, extra and source selectors require resolving a fork.
            keys_only(entry, {"name"}, label)
            name = entry.get("name")
            if not isinstance(name, str) or not DIST_NAME.fullmatch(name):
                reject(f"{label} contains an invalid dependency name")
            names.append(canonical(name))
        if len(names) != len(set(names)):
            reject(f"{label} contains duplicate dependencies")
        return names

    def validate_metadata(metadata, label):
        keys_only(metadata, {"requires-dist"}, label)
        if "requires-dist" not in metadata:
            return None
        requirements = metadata["requires-dist"]
        if not isinstance(requirements, list):
            reject(f"{label}.requires-dist must be an array")
        names = []
        for requirement in requirements:
            keys_only(requirement, {"name", "specifier"}, label)
            req_name = requirement.get("name")
            if not isinstance(req_name, str) or not DIST_NAME.fullmatch(req_name):
                reject(f"{label} contains an invalid requirement name")
            if "specifier" in requirement and not isinstance(requirement["specifier"], str):
                reject(f"{label} contains an invalid requirement specifier")
            names.append(canonical(req_name))
        return names

    def version_tuple(parts):
        return tuple(int(part or "0") for part in parts)

    keys_only(data, {"version", "revision", "requires-python", "package"}, "lock")
    if type(data.get("version")) is not int or data["version"] != 1:
        reject("unsupported uv lock version")
    revision = data.get("revision", 0)
    if type(revision) is not int or not 0 <= revision <= 5:
        reject("unsupported uv lock revision")
    raw_python = data.get("requires-python")
    if not isinstance(raw_python, str) or not raw_python.strip():
        reject("requires-python must be a simple >=major.minor lower bound with an optional <major.minor upper bound")
    lower = upper = None
    for part in raw_python.split(","):
        match = _BOUND.fullmatch(part.strip())
        if not match:
            reject(
                "requires-python must be a simple >=major.minor lower bound with an optional <major.minor upper bound"
            )
        bound = version_tuple(match.groups()[1:])
        if match.group(1) == ">=":
            if lower is not None:
                reject("requires-python contains duplicate >= bounds")
            lower = bound
        else:
            if upper is not None:
                reject("requires-python contains duplicate < bounds")
            upper = bound
    if lower is None:
        reject("requires-python must include a >=major.minor lower bound")
    if upper is not None and upper <= lower:
        reject("requires-python range is empty")
    normalized_range = ">=" + ".".join(map(str, lower))
    if upper is not None:
        normalized_range += ",<" + ".".join(map(str, upper))
    packages = data.get("package")
    if not isinstance(packages, list) or not packages:
        reject("missing package entries")

    pins = {}
    wheel_hashes = {}
    graph = {}
    root = None
    root_metadata_names = None
    for package in packages:
        keys_only(
            package, {"name", "version", "source", "dependencies", "metadata", "sdist", "wheels"}, "package"
        )
        name, version = package.get("name"), package.get("version")
        if not isinstance(name, str) or not isinstance(version, str) or not PIN.fullmatch(f"{name}=={version}"):
            reject("invalid exact package name/version")
        name = canonical(name)
        version_key = pep440_key(version)
        if version_key is None:
            reject(f"{name} is not locked to a valid PEP 440 version")
        if name in graph:
            reject(f"multiple entries for {name}")
        graph[name] = dependencies(package.get("dependencies", []), f"dependencies of {name}")
        metadata_names = None
        if "metadata" in package:
            metadata_names = validate_metadata(package["metadata"], f"metadata of {name}")

        source = package.get("source")
        if source == {"virtual": "."}:
            if root is not None:
                reject("multiple virtual project roots")
            if "wheels" in package or "sdist" in package:
                reject("virtual root cannot have distribution artifacts")
            root_metadata_names = metadata_names
            root = name
            continue
        if source != {"registry": _PYPI}:
            reject(f"{name} is not locked to the public PyPI registry")

        wheels = package.get("wheels")
        if not isinstance(wheels, list) or not wheels:
            reject(f"{name} has no locked wheel")
        artifacts = []
        artifact_hashes = {}
        for wheel in wheels:
            keys_only(wheel, {"url", "hash", "size", "upload-time"}, f"wheel of {name}")
            url = wheel.get("url")
            if not isinstance(url, str):
                reject(f"{name} has invalid wheel metadata")
            try:
                parsed = urlsplit(url)
            except ValueError:
                reject(f"{name} has invalid wheel URL")
            if (
                parsed.scheme != "https"
                or parsed.netloc != "files.pythonhosted.org"
                or parsed.query
                or parsed.fragment
                or not parsed.path.endswith(("-py3-none-any.whl", "-py2.py3-none-any.whl"))
            ):
                reject(f"{name} has a non-universal or non-PyPI wheel")
            artifact = unquote(parsed.path.rsplit("/", 1)[-1])
            if not _wheel_matches_package(artifact, name, version_key):
                reject(f"{name} has a wheel filename that does not match {name}=={version}")
            if not isinstance(wheel.get("hash"), str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", wheel["hash"]):
                reject(f"{name} has invalid wheel hash metadata")
            if "size" in wheel and (type(wheel["size"]) is not int or wheel["size"] <= 0):
                reject(f"{name} has invalid wheel size metadata")
            digest = wheel["hash"][7:]
            recorded = artifact_hashes.get(artifact)
            if recorded is None:
                # This is metadata only: never open or download the lock URL.
                artifact_hashes[artifact] = digest
                artifacts.append((artifact, digest))
            elif recorded != digest:
                # One artifact with two different digests is ambiguous: the lock
                # no longer says which bytes it authorizes.
                reject(f"{name} has conflicting hashes for wheel {artifact}")
        wheel_hashes[name] = tuple(artifacts)
        pins[name] = version

    if root is None:
        reject("expected one virtual root project (source = { virtual = \".\" })")
    if any(target == root for targets in graph.values() for target in targets):
        reject("a dependency refers to the excluded virtual root")
    missing = set(target for targets in graph.values() for target in targets) - graph.keys()
    if missing:
        reject("dependency closure is incomplete: " + ", ".join(sorted(missing)))
    # Reject orphan packages from a lock representing more than the supported root scope.
    reachable = set()
    pending = [root]
    while pending:
        name = pending.pop()
        if name not in reachable:
            reachable.add(name)
            pending.extend(graph[name])
    if reachable != graph.keys():
        reject("lock contains packages outside the virtual root dependency closure")
    if root_metadata_names is not None:
        if len(root_metadata_names) != len(set(root_metadata_names)):
            reject("virtual root metadata.requires-dist contains duplicate requirements")
        if set(root_metadata_names) != set(graph[root]):
            reject("virtual root metadata.requires-dist does not match its dependencies")
    return Snapshot(
        pins,
        "uv",
        root,
        normalized_range,
        lower,
        upper,
        direct_dependencies=frozenset(graph[root]),
        _graph=graph,
        wheel_hashes=wheel_hashes,
    )


def validate_snapshot(snapshot: Snapshot, *, python_info=None) -> None:
    """Check the interpreter that will create the probe environment."""
    if snapshot.format == "uv":
        version = sys.version_info if python_info is None else python_info
        current = tuple(version[:3])
        if (
            version[3] != "final"
            or current < snapshot.lower_python
            or (snapshot.upper_python is not None and current >= snapshot.upper_python)
        ):
            label = (f"running Python {sys.version.split()[0]}" if python_info is None
                     else "selected Python " + ".".join(map(str, current)))
            raise ValueError(f"{label} does not satisfy uv lock range {snapshot.requires_python}")


def validate_pair(good: Snapshot, bad: Snapshot, *, executing: bool = False,
                  python_info=None) -> None:
    """Do not bisect across a different root project or supported Python range."""
    if good.format == bad.format == "uv":
        if good.root_project != bad.root_project:
            raise ValueError("uv locks describe different virtual project roots")
        if good.requires_python != bad.requires_python:
            raise ValueError("uv locks have different requires-python ranges")
    if executing:
        if good.format != bad.format:
            raise ValueError("mixed snapshot formats are ambiguous for bisect; use two uv locks or two flat snapshots")
        for snapshot in (good, bad):
            validate_snapshot(snapshot, python_info=python_info)

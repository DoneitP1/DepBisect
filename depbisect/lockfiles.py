"""Read a deliberately small, fail-closed subset of uv's universal lockfile."""
from dataclasses import dataclass
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

from .core import DIST_NAME, PIN, canonical, read_pins

try:
    import tomllib
except ImportError:  # Python 3.10 remains supported for flat snapshots.
    tomllib = None

_RANGE = re.compile(
    r">=\s*(\d+)\.(\d+)(?:\.(\d+))?(?:\s*,\s*<\s*(\d+)\.(\d+)(?:\.(\d+))?)?"
)
_PYPI = "https://pypi.org/simple"


@dataclass(frozen=True)
class Snapshot:
    pins: dict[str, str]
    format: str
    root_project: str | None = None
    requires_python: str | None = None
    lower_python: tuple[int, int, int] | None = None
    upper_python: tuple[int, int, int] | None = None

    def metadata(self) -> dict:
        return {
            "format": self.format,
            "packages": len(self.pins),
            "root_project": self.root_project,
            "requires_python": self.requires_python,
        }


def read_snapshot(path: Path) -> Snapshot:
    """Detect a uv lock by .lock suffix; anything else is a flat pin file."""
    if path.suffix.lower() != ".lock":
        return Snapshot(read_pins(path), "flat")
    if tomllib is None:
        raise ValueError("uv.lock parsing requires Python 3.11+; flat pins work on 3.10")
    try:
        with path.open("rb") as stream:
            value = tomllib.load(stream)
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        # Avoid leaking arbitrary potentially private TOML content in diagnostics.
        raise ValueError(f"{path.name}: invalid uv TOML") from exc
    return _parse_uv(value, path.name)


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
        if len(names) != len(set(names)):
            reject(f"{label}.requires-dist contains duplicate requirements")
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
    match = _RANGE.fullmatch(raw_python.strip()) if isinstance(raw_python, str) else None
    if not match:
        reject("requires-python must be a simple >=major.minor range, optionally followed by <major.minor")
    lower = version_tuple(match.groups()[:3])
    upper = version_tuple(match.groups()[3:]) if match.group(4) else None
    if upper and upper <= lower:
        reject("requires-python range is empty")
    normalized_range = ">=" + ".".join(map(str, lower))
    if upper:
        normalized_range += ",<" + ".".join(map(str, upper))
    packages = data.get("package")
    if not isinstance(packages, list) or not packages:
        reject("missing package entries")

    pins = {}
    graph = {}
    root = None
    root_meta_reqs = None
    for package in packages:
        keys_only(
            package, {"name", "version", "source", "dependencies", "metadata", "sdist", "wheels"}, "package"
        )
        name, version = package.get("name"), package.get("version")
        if not isinstance(name, str) or not isinstance(version, str) or not PIN.fullmatch(f"{name}=={version}"):
            reject("invalid exact package name/version")
        name = canonical(name)
        if name in graph:
            reject(f"multiple entries for {name}")
        graph[name] = dependencies(package.get("dependencies", []), f"dependencies of {name}")
        meta_reqs = None
        if "metadata" in package:
            meta_reqs = validate_metadata(package["metadata"], f"metadata of {name}")

        source = package.get("source")
        if source == {"virtual": "."}:
            if root is not None:
                reject("multiple virtual project roots")
            if "wheels" in package or "sdist" in package:
                reject("virtual root cannot have distribution artifacts")
            root = name
            root_meta_reqs = meta_reqs
            continue
        if source != {"registry": _PYPI}:
            reject(f"{name} is not locked to the public PyPI registry")

        wheels = package.get("wheels")
        if not isinstance(wheels, list) or not wheels:
            reject(f"{name} has no locked wheel")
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
            if not isinstance(wheel.get("hash"), str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", wheel["hash"]):
                reject(f"{name} has invalid wheel hash metadata")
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
    if root_meta_reqs is not None and set(root_meta_reqs) != set(graph[root]):
        reject(f"virtual root {root} metadata.requires-dist does not match its dependencies")
    return Snapshot(pins, "uv", root, normalized_range, lower, upper)


def validate_pair(good: Snapshot, bad: Snapshot, *, executing: bool = False) -> None:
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
            if snapshot.format == "uv":
                current = tuple(sys.version_info[:3])
                if (
                    sys.version_info.releaselevel != "final"
                    or current < snapshot.lower_python
                    or (snapshot.upper_python is not None and current >= snapshot.upper_python)
                ):
                    raise ValueError(f"running Python {sys.version.split()[0]} does not satisfy uv lock range {snapshot.requires_python}")

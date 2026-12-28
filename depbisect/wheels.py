"""Compare snapshot pins with the wheel file names in a local directory."""
from dataclasses import dataclass
from pathlib import Path
import re

from .core import DIST_NAME, canonical

# Each compatibility tag can be a set joined with dots, such as py2.py3.
_WHEEL = re.compile(r"(?P<name>[^-]+)-(?P<version>[^-]+)(?:-[0-9][\w.]*)?(?:-\w+(?:\.\w+)*){3}\.whl",
                    re.IGNORECASE | re.ASCII)
_PRE = {"alpha": "a", "beta": "b", "c": "rc", "pre": "rc", "preview": "rc"}
# The version pattern of PEP 440, appendix B, without surrounding whitespace.
_VERSION = re.compile(r"""
    v?(?:(?P<epoch>[0-9]+)!)?(?P<release>[0-9]+(?:\.[0-9]+)*)
    (?:[-_.]?(?P<pre>alpha|a|beta|b|preview|pre|c|rc)[-_.]?(?P<pre_n>[0-9]+)?)?
    (?P<post>-(?P<post_n1>[0-9]+)|[-_.]?(?:post|rev|r)[-_.]?(?P<post_n2>[0-9]+)?)?
    (?P<dev>[-_.]?dev[-_.]?(?P<dev_n>[0-9]+)?)?
    (?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?
""", re.VERBOSE | re.IGNORECASE | re.ASCII)


@dataclass(frozen=True)
class MissingWheel:
    name: str
    version: str
    snapshots: tuple[str, ...]


def _version_key(text):
    """Return (public, local) so that different spellings of a version are equal."""
    match = _VERSION.fullmatch(text)
    if match is None:
        return text.lower(), None
    release = [int(part) for part in match["release"].split(".")]
    while len(release) > 1 and release[-1] == 0:
        release.pop()
    pre = match["pre"] and match["pre"].lower()
    public = (
        int(match["epoch"] or 0),
        tuple(release),
        pre and (_PRE.get(pre, pre), int(match["pre_n"] or 0)),
        match["post"] and int(match["post_n1"] or match["post_n2"] or 0),
        match["dev"] and int(match["dev_n"] or 0),
    )
    local = match["local"] and tuple(
        int(part) if part.isdigit() else part for part in re.split(r"[-_.]", match["local"].lower()))
    return public, local


def read_wheelhouse(directory: Path):
    """Return the versions per normalized name, and the .whl names that are not valid."""
    available, invalid = {}, []
    for path in sorted(directory.iterdir()):
        if path.suffix.lower() != ".whl" or not path.is_file():
            continue
        match = _WHEEL.fullmatch(path.name)
        if match is None or not DIST_NAME.fullmatch(match["name"]) or not _VERSION.fullmatch(match["version"]):
            invalid.append(path.name)
            continue
        available.setdefault(canonical(match["name"]), set()).add(_version_key(match["version"]))
    return available, invalid


def missing_wheels(good, bad, available):
    """List the pins of either snapshot that no wheel file name matches."""
    needed = {}
    for label, pins in (("good", good), ("bad", bad)):
        for name, version in pins.items():
            needed.setdefault((name, version), []).append(label)
    missing = []
    for (name, version), labels in sorted(needed.items()):
        public, local = _version_key(version)
        # As in pip, a pin without a local label also accepts a wheel that has one.
        if not any(public == have and local in (None, have_local) for have, have_local in available.get(name, ())):
            missing.append(MissingWheel(name, version, tuple(labels)))
    return tuple(missing)

"""Static version-range assertions for selected pins."""

import re

from .core import DIST_NAME, canonical

# One package name, optionally followed by packaging version specifiers.
_REQUIREMENT = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?)\s*(.*)$")
CHECK_STATUSES = ("IN_RANGE", "OUT_OF_RANGE", "ABSENT")


def _packaging():
    try:
        from packaging.specifiers import InvalidSpecifier, SpecifierSet
        from packaging.version import InvalidVersion, Version
    except ImportError:
        raise ValueError(
            "version-range checks need packaging; install depbisect-cli[pep440]"
        ) from None
    return SpecifierSet, InvalidSpecifier, Version, InvalidVersion


def parse_requirement(text):
    """Split ``name<specifier>`` into a normalized name and a SpecifierSet."""
    SpecifierSet, InvalidSpecifier, _, _ = _packaging()
    if not isinstance(text, str):
        raise ValueError("expected a requirement such as 'name>=1.0'")
    match = _REQUIREMENT.fullmatch(text.strip())
    if match is None or not DIST_NAME.fullmatch(match.group(1)):
        raise ValueError(f"expected a package name followed by version specifiers: {text!r}")
    name, specifier = canonical(match.group(1)), match.group(2).strip()
    if not specifier:
        raise ValueError(f"{text!r} has no version specifier; add one such as '>=1.0'")
    try:
        return name, SpecifierSet(specifier)
    except InvalidSpecifier:
        raise ValueError(
            f"invalid version specifier in {text!r}; use packaging specifiers such as '>=1.0,<2'"
        ) from None


def check_ranges(snapshot, requirements):
    """Report whether each selected pin is present and inside its version range.

    Names are matched after normalization, as in the snapshot readers. Pins are
    compared as PEP 440 versions using packaging specifiers, so a prerelease is
    judged by its version value instead of being rejected because it is a
    prerelease.
    """
    _, _, Version, InvalidVersion = _packaging()
    checks = []
    seen = set()
    for text in requirements:
        name, specifier = parse_requirement(text)
        if name in seen:
            raise ValueError(f"duplicate requirement for package {name}")
        seen.add(name)
        pin = snapshot.pins.get(name)
        if pin is None:
            status = "ABSENT"
        else:
            try:
                version = Version(pin)
            except InvalidVersion:
                raise ValueError(f"invalid PEP 440 version in {name}=={pin}") from None
            status = "IN_RANGE" if specifier.contains(version, prereleases=True) else "OUT_OF_RANGE"
        checks.append({
            "requirement": text,
            "name": name,
            "specifier": str(specifier),
            "version": pin,
            "status": status,
        })
    satisfied = all(check["status"] == "IN_RANGE" for check in checks)
    return {
        "status": "SATISFIED" if satisfied else "UNSATISFIED",
        "snapshot": snapshot.metadata(),
        "checked": checks,
    }

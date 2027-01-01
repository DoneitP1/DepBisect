"""Static inventory and optional byte integrity checks for local wheels."""
import hashlib
import os
import stat


def inventory(good, bad, directory, report_unused=False, *, check_tags=False):
    """Return required pin records and their matching wheel filenames."""
    from .core import canonical
    try:
        from packaging.tags import sys_tags
        from packaging.utils import InvalidWheelFilename, parse_wheel_filename
        from packaging.version import InvalidVersion, Version
    except ImportError:
        raise ValueError("check-wheelhouse needs packaging; install depbisect-cli[pep440]") from None

    supported = set(sys_tags()) if check_tags else None
    found, compatible, ignored = {}, {}, []
    for path in sorted(directory.iterdir(), key=lambda entry: entry.name):
        if not path.name.lower().endswith(".whl"):
            continue
        if not path.is_file():
            ignored.append(path.name)
            continue
        try:
            name, version, _, tags = parse_wheel_filename(path.name)
        except InvalidWheelFilename:
            ignored.append(path.name)
            continue
        key = canonical(name), version
        found.setdefault(key, []).append(path.name)
        if supported is not None and not supported.isdisjoint(tags):
            compatible.setdefault(key, []).append(path.name)

    required = {}
    for side, pins in (("good", good), ("bad", bad)):
        for name, text in pins.items():
            try:
                version = Version(text)
            except InvalidVersion:
                raise ValueError(f"invalid PEP 440 version in {canonical(name)}=={text}") from None
            key = canonical(name), version
            entry = required.setdefault(key, {"name": key[0], "version": str(version), "snapshots": []})
            entry["snapshots"].append(side)

    entries = []
    for key, entry in sorted(required.items(), key=lambda pair: pair[0]):
        item = {**entry, "wheels": found.get(key, [])}
        if check_tags:
            item["compatible_wheels"] = compatible.get(key, [])
        entries.append(item)
    missing = [entry for entry in entries if not entry["wheels"]]
    result = {"required": entries, "missing": missing, "ignored_wheel_filenames": ignored,
              "note": "Wheel filename presence only; compatibility and integrity have not been verified."}
    if check_tags:
        result["incompatible"] = [entry for entry in entries if entry["wheels"] and not entry["compatible_wheels"]]
        result["note"] = "Checked filename tags for the running Python only. Wheel contents and integrity are unverified."
    if report_unused:
        # Valid wheel filenames that neither snapshot requires. Read-only:
        # these stale artifacts are reported, never modified or deleted.
        result["unused_wheel_filenames"] = sorted(
            filename for key, filenames in found.items() if key not in required
            for filename in filenames)
    return result


def _wheel_sha256(path):
    digest = hashlib.sha256()
    try:
        # Recheck the opened descriptor: a wheel may have been replaced
        # since inventory. O_NONBLOCK (where supported) avoids opening a
        # substituted FIFO blocking the process before the regular-file test.
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("not a regular file")
            while chunk := os.read(fd, 1024 * 1024):
                digest.update(chunk)
        finally:
            os.close(fd)
    except OSError:
        raise OSError(f"could not hash local wheel {path.name!r}") from None
    return digest.hexdigest()


def verify_hashes(report, good, bad, directory):
    """Check exact lock filenames, per snapshot, without opening wheel archives."""
    if any(snapshot.wheel_hashes is None for snapshot in (good, bad)):
        raise ValueError("--verify-hashes requires two supported uv locks")
    digests = {}
    checks = []
    for side, snapshot in (("good", good), ("bad", bad)):
        for entry in report["required"]:
            if side not in entry["snapshots"]:
                continue
            # Never construct a local path from lock metadata. Only filenames
            # already found by inventory for the matching package/version.
            available = set(entry["wheels"])
            artifacts = []
            for filename, expected in sorted(set(snapshot.wheel_hashes[entry["name"]])):
                artifact = {"filename": filename, "expected_sha256": expected, "status": "MISSING"}
                if filename in available:
                    if filename not in digests:
                        digests[filename] = _wheel_sha256(directory / filename)
                    actual = digests[filename]
                    artifact["actual_sha256"] = actual
                    artifact["status"] = "MATCH" if actual == expected else "MISMATCH"
                artifacts.append(artifact)
            # Alternatives need not all be present, but an altered local
            # locked artifact is an integrity failure even if another matches.
            statuses = {artifact["status"] for artifact in artifacts}
            if "MISMATCH" in statuses:
                status = "MISMATCH"
            else:
                status = "MATCH" if "MATCH" in statuses else "MISSING"
            checks.append({"snapshot": side, "name": entry["name"], "version": snapshot.pins[entry["name"]],
                           "status": status, "artifacts": artifacts})
    return {"packages": checks, "verified": all(check["status"] == "MATCH" for check in checks),
            "note": "Byte comparison against exact locked wheel filenames only; compatibility and authenticity are not verified."}

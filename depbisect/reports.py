"""Version negotiation for opt-in machine-readable reports."""

REPORT_VERSION = 1
_REPORT_MODES = {"diff", "probe", "bisect"}
_DIFF_STAT_KEYS = (
    "additions",
    "removals",
    "version_changes",
    "role_only_changes",
    "total",
)


def _valid_payload(mode, payload):
    if mode == "diff":
        # Default diff JSON is a list of changes. --stats uses a counts object.
        return isinstance(payload, (list, dict))
    return isinstance(payload, dict)


def envelope(mode, payload, *, version=REPORT_VERSION):
    if mode not in _REPORT_MODES or type(version) is not int or version != REPORT_VERSION:
        raise ValueError("unsupported report mode or version")
    if not _valid_payload(mode, payload):
        raise ValueError("invalid report payload")
    return {"schema_version": version, "mode": mode, "report": payload}


def unwrap(payload, *, mode):
    """Read the selected envelope, leaving legacy documents untouched."""
    if not isinstance(payload, dict) or "schema_version" not in payload:
        return payload
    if type(payload["schema_version"]) is not int or payload["schema_version"] != REPORT_VERSION:
        raise ValueError("unsupported report schema version")
    if payload.get("mode") != mode or "report" not in payload:
        raise ValueError("unexpected report mode or missing payload")
    result = payload["report"]
    if not _valid_payload(mode, result):
        raise ValueError("invalid report payload")
    return result


def _versions_equal(before, after, *, pep440):
    if not pep440:
        return before == after
    from packaging.version import Version
    return Version(before) == Version(after)


def diff_stats(changes, *, pep440=False):
    """Count additions, removals, version changes and role-only changes."""
    counts = {key: 0 for key in _DIFF_STAT_KEYS}
    for change in changes:
        if change.before is None:
            counts["additions"] += 1
        elif change.after is None:
            counts["removals"] += 1
        elif not _versions_equal(change.before, change.after, pep440=pep440):
            counts["version_changes"] += 1
        else:
            counts["role_only_changes"] += 1
        counts["total"] += 1
    return counts


def format_diff_stats(stats):
    return (
        "Changes: "
        f"additions={stats['additions']}, "
        f"removals={stats['removals']}, "
        f"version changes={stats['version_changes']}, "
        f"role-only changes={stats['role_only_changes']}, "
        f"total={stats['total']}"
    )

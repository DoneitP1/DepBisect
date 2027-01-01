"""Version negotiation for opt-in machine-readable reports."""

REPORT_VERSION = 1
_REPORT_MODES = {"diff", "probe", "bisect"}


def envelope(mode, payload, *, version=REPORT_VERSION):
    if mode not in _REPORT_MODES or type(version) is not int or version != REPORT_VERSION:
        raise ValueError("unsupported report mode or version")
    # A diff report is a list of changes, or the counts object from `--stats`.
    expected = (list, dict) if mode == "diff" else dict
    if not isinstance(payload, expected):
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
    if not isinstance(result, (list, dict) if mode == "diff" else dict):
        raise ValueError("invalid report payload")
    return result

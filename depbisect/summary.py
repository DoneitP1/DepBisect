"""Render a saved bisect report using only fields intended for sharing."""

import json
from collections import Counter

from .core import PIN, Outcome, canonical
from .reports import unwrap

_NOTES = {
    "FOUND": "Reported as 1-minimal for this test. Other failing sets may exist.",
    "PARTIAL": "The candidate failed, but 1-minimality is unverified.",
    "NO_CHANGES": "The snapshots have identical pins.",
    "BASELINE_NOT_PASSING": "No passing baseline was established.",
    "REGRESSION_NOT_REPRODUCED": "No consistent failure was established.",
}

_STOP_REASONS = {
    "FIRST_FAILURE_NOT_ESTABLISHED": "no failing group was established",
    "RESIDUAL_EMPTY": "no residual changes remain",
    "RESIDUAL_PASS": "the residual passed",
    "RESIDUAL_UNKNOWN": "the residual outcome is UNKNOWN",
    "BUDGET_EXHAUSTED": "probe budget exhausted",
    "GROUP_NOT_VERIFIED": "the last group is not verified",
    "TIME_BUDGET_EXHAUSTED": "time budget exhausted",
}


def _rows(changes):
    if not isinstance(changes, list):
        raise TypeError
    rows = {}
    for change in changes:
        name = change["name"]
        before, after = change["before"], change["after"]
        if not isinstance(name, str) or name != canonical(name):
            raise ValueError
        if name in rows or before == after:
            raise ValueError
        cells = []
        for version in (before, after):
            if version is None:
                cells.append("absent")
            elif isinstance(version, str) and PIN.fullmatch(f"{name}=={version}"):
                cells.append(f"`{version}`")
            else:
                raise ValueError
        rows[name] = f"| `{name}` | {cells[0]} | {cells[1]} |"
    return rows


def _removals(unknown, skipped, names):
    if not isinstance(unknown, list) or not isinstance(skipped, list):
        raise TypeError
    removals = unknown + skipped
    if any(not isinstance(name, str) or name != canonical(name) for name in removals):
        raise ValueError
    if len(set(removals)) != len(removals) or not set(removals) <= names:
        raise ValueError
    return unknown, skipped


def _validate_failure(changes, trials, repeats):
    observed = [t["outcome"] for t in trials if t["changes"] == changes]
    if len(observed) != repeats or set(observed) != {"FAIL"}:
        raise ValueError


def _disjoint(report, status, rows, unknown, skipped, candidates, repeats):
    if "disjoint_search" not in report:
        return []
    section = report["disjoint_search"]
    if not isinstance(section, dict):
        raise TypeError
    groups = section["groups"]
    if not isinstance(groups, list):
        raise TypeError
    stop = section["stop_reason"]
    if not isinstance(stop, str) or stop not in _STOP_REASONS:
        raise ValueError
    remaining = None
    if "remaining_changes" in section:
        remaining = _rows(section["remaining_changes"])
    parsed = []
    seen = set()
    for group in groups:
        if not isinstance(group, dict):
            raise TypeError
        group_rows = _rows(group["changes"])
        if not group_rows:
            raise ValueError
        one_minimal = group["one_minimal"]
        if type(one_minimal) is not bool:
            raise ValueError
        group_unknown, group_skipped = _removals(
            group["unknown_removals"], group["budget_skipped_removals"], group_rows.keys()
        )
        if bool(group_unknown or group_skipped) == one_minimal:
            raise ValueError
        if seen & group_rows.keys():
            raise ValueError
        seen |= group_rows.keys()
        if parsed:
            _validate_failure(group["changes"], report["trials"], repeats)
        parsed.append((group_rows, one_minimal, group_unknown, group_skipped))
    if len(seen) > candidates:
        raise ValueError
    if bool(parsed) != (status in ("FOUND", "PARTIAL")):
        raise ValueError
    if parsed:
        first_rows, first_minimal, first_unknown, first_skipped = parsed[0]
        if (first_rows != rows or first_minimal is not report["one_minimal"] or
                set(first_unknown) != set(unknown) or set(first_skipped) != set(skipped)):
            raise ValueError
    if any(not minimal for _, minimal, _, _ in parsed[:-1]):
        raise ValueError
    if parsed:
        if not parsed[-1][1]:
            if stop not in ("GROUP_NOT_VERIFIED", "TIME_BUDGET_EXHAUSTED"):
                raise ValueError
        elif stop in ("GROUP_NOT_VERIFIED", "FIRST_FAILURE_NOT_ESTABLISHED"):
            raise ValueError
    elif stop not in ("FIRST_FAILURE_NOT_ESTABLISHED", "TIME_BUDGET_EXHAUSTED"):
        raise ValueError
    if remaining is not None:
        verified = set()
        for group_rows, one_minimal, _, _ in parsed:
            if one_minimal:
                verified |= group_rows.keys()
        if remaining.keys() & verified:
            raise ValueError
        if parsed and bool(remaining) == (stop == "RESIDUAL_EMPTY"):
            raise ValueError
    lines = []
    for number, (group_rows, one_minimal, group_unknown, group_skipped) in enumerate(parsed[1:], 2):
        lines.append(f"### Additional failing group {number} ({len(group_rows)} of {candidates})")
        table = ["| Package | Before | After |", "| --- | --- | --- |"]
        table.extend(group_rows[name] for name in sorted(group_rows))
        lines.append("\n".join(table))
        lines.append("Verified 1-minimal." if one_minimal else "1-minimality unverified.")
        checks = [f"- UNKNOWN without `{name}`" for name in sorted(group_unknown)]
        checks += [f"- Budget exhausted before removing `{name}`" for name in sorted(group_skipped)]
        if checks:
            lines.append("\n".join(checks))
    lines.append(f"Disjoint search stop: `{stop}` ({_STOP_REASONS[stop]}).")
    lines.append("Only disjoint residuals are searched; passing residuals do not exclude other failures.")
    return lines


def _attempts(trials, summary):
    if not isinstance(trials, list) or not isinstance(summary, dict):
        raise TypeError
    attempts = len(trials)
    counts = Counter(Outcome(t["outcome"]) for t in trials)
    if type(summary["probes"]) is not int or summary["probes"] != attempts:
        raise ValueError
    for outcome in Outcome:
        total = summary["outcomes"][outcome.value]
        if type(total) is not int or total != counts[outcome]:
            raise ValueError
    repeats = summary.get("repeats", 1)
    if type(repeats) is not int or repeats < 1:
        raise ValueError
    if attempts % repeats:
        if summary.get("time_budget_exhausted") is not True:
            raise ValueError
        incomplete = trials[-(attempts % repeats):]
        if any(t["changes"] != incomplete[0]["changes"] for t in incomplete):
            raise ValueError
    totals = ", ".join(f"{o.value} {counts[o]}" for o in Outcome)
    unit = "attempt" if attempts == 1 else "attempts"
    return f"{attempts} {unit} ({totals})", repeats


def _markdown(report):
    status = report["status"]
    note = _NOTES[status]
    rows = _rows(report["changes"])
    trials, summary = report["trials"], report["summary"]
    counts, repeats = _attempts(trials, summary)
    candidates = summary["candidate_changes"]
    if type(candidates) is not int or candidates < len(rows):
        raise ValueError
    if report["one_minimal"] is not (status == "FOUND"):
        raise ValueError
    if bool(rows) != (status in ("FOUND", "PARTIAL")):
        raise ValueError
    if rows:
        _validate_failure(report["changes"], trials, repeats)

    unknown, skipped = _removals(
        report["unknown_removals"], report["budget_skipped_removals"], rows.keys()
    )
    removals = unknown + skipped
    if bool(removals) != (status == "PARTIAL"):
        raise ValueError

    if not trials:
        if status != "BASELINE_NOT_PASSING":
            raise ValueError
        note = "No baseline attempt was recorded."
    elif status == "REGRESSION_NOT_REPRODUCED" and len(trials) == repeats:
        note = "No attempt on the changed snapshot was recorded."

    lines = [f"## DepBisect `{status}`", counts, note]
    if "masked_scan" in report:
        scan = report["masked_scan"]
        attempted, unknown = scan["attempted"], scan["unknown"]
        if type(attempted) is not int or type(unknown) is not int or not 0 <= unknown <= attempted:
            raise ValueError
        stop = {
            "FAILURE_FOUND": "Stopped at the first failure.",
            "ALL_SUBSETS_TESTED": "All proper subsets were attempted.",
            "BUDGET_EXHAUSTED": "Probe budget exhausted.",
            "TIME_BUDGET_EXHAUSTED": "Time budget exhausted.",
        }[scan["stop_reason"]]
        lines.append(f"Masked scan after a passing update: {attempted} subsets attempted "
                     f"({unknown} UNKNOWN). {stop}")
    if rows:
        lines.append(f"### Failing subset ({len(rows)} of {candidates})")
        table = ["| Package | Before | After |", "| --- | --- | --- |"]
        table.extend(rows[name] for name in sorted(rows))
        lines.append("\n".join(table))
    if removals:
        checks = [f"- UNKNOWN without `{name}`" for name in sorted(unknown)]
        checks += [f"- Budget exhausted before removing `{n}`" for n in sorted(skipped)]
        lines.append("\n".join(checks))
    lines.extend(_disjoint(report, status, rows, unknown, skipped, candidates, repeats))
    if summary.get("time_budget_exhausted") is True:
        lines.append("Search time budget exhausted; incomplete repeat groups are UNKNOWN.")
    if repeats > 1:
        lines.append(
            f"Requested {repeats} attempts per candidate. "
            "Mixed outcomes make a candidate UNKNOWN."
        )
    inputs = report["inputs"]
    source = inputs["good_snapshot"]["format"]
    if source not in ("uv", "flat") or source != inputs["bad_snapshot"]["format"]:
        raise ValueError
    if source == "uv":
        lines.append("The uv projection used pins without verifying wheel hashes.")
    return "\n\n".join(lines)


def summarize(path):
    """Read a bisect JSON file without replaying probes or echoing free text."""
    try:
        return _markdown(unwrap(json.loads(path.read_bytes()), mode="bisect"))
    except OSError as exc:
        raise ValueError("cannot read bisect report") from exc
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        raise ValueError("invalid bisect report (expected bisect --json)") from exc

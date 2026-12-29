"""Render a saved bisect report using only fields intended for sharing."""

import json
from collections import Counter

from .core import PIN, Outcome, canonical, confirmation_status, validate_confirmation
from .reports import unwrap

_NOTES = {
    "FOUND": "Reported as 1-minimal for this test. Other failing sets may exist.",
    "PARTIAL": "The candidate failed, but 1-minimality is unverified.",
    "NO_CHANGES": "The snapshots have identical pins.",
    "BASELINE_NOT_PASSING": "No passing baseline was established.",
    "REGRESSION_NOT_REPRODUCED": "No consistent failure was established.",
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


def _confirmation(report, repeats):
    block, summary = report["confirmation"], report["summary"]
    requested, fresh = block["requested"], block["trials"]
    budget = summary["budget"]
    if type(budget) is not int or not requested or not isinstance(fresh, list) or len(fresh) > requested:
        raise ValueError
    validate_confirmation(requested, budget, repeats)
    count = len(report["trials"])
    total = count + len(fresh)
    if summary["total_probes"] != total or summary["remaining_budget"] != budget - total:
        raise ValueError
    if count > budget - requested or any(t["changes"] != report["changes"] for t in fresh):
        raise ValueError
    if report["changes"]:
        status = confirmation_status(requested, [Outcome(t["outcome"]) for t in fresh])
    elif not fresh:
        status = "NO_CANDIDATE"
    else:
        raise ValueError
    if status != block["status"]:
        raise ValueError
    return f"Final confirmation: {status} ({len(fresh)}/{requested} fresh probes)."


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
        observed = [t["outcome"] for t in trials if t["changes"] == report["changes"]]
        if len(observed) != repeats or set(observed) != {"FAIL"}:
            raise ValueError

    unknown = report["unknown_removals"]
    skipped = report["budget_skipped_removals"]
    if not isinstance(unknown, list) or not isinstance(skipped, list):
        raise TypeError
    removals = unknown + skipped
    if bool(removals) != (status == "PARTIAL"):
        raise ValueError
    if len(set(removals)) != len(removals) or not set(removals) <= rows.keys():
        raise ValueError

    if not trials:
        if status != "BASELINE_NOT_PASSING":
            raise ValueError
        note = "No baseline attempt was recorded."
    elif status == "REGRESSION_NOT_REPRODUCED" and len(trials) == repeats:
        note = "No attempt on the changed snapshot was recorded."

    lines = [f"## DepBisect `{status}`", counts, note]
    if "confirmation" in report:
        lines.append(_confirmation(report, repeats))
    if rows:
        lines.append(f"### Failing subset ({len(rows)} of {candidates})")
        table = ["| Package | Before | After |", "| --- | --- | --- |"]
        table.extend(rows[name] for name in sorted(rows))
        lines.append("\n".join(table))
    if removals:
        checks = [f"- UNKNOWN without `{name}`" for name in sorted(unknown)]
        checks += [f"- Budget exhausted before removing `{n}`" for n in sorted(skipped)]
        lines.append("\n".join(checks))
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

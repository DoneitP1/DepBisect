"""Compare two saved bisect reports without running probes."""

import json
import re

from .core import PIN, VERSION, Outcome, canonical
from .reports import unwrap

_SHA256 = re.compile(r"[0-9a-f]{64}")
_SIDES = ("good", "bad")
_STATUSES = ("FOUND", "PARTIAL", "NO_CHANGES", "BASELINE_NOT_PASSING",
             "REGRESSION_NOT_REPRODUCED")
_INVALID = "invalid bisect report (expected bisect --json)"
_PLAIN_FIELDS = ("status", "candidate_changes", "attempts", "outcomes")
_DIFFERENT_INPUTS = (
    "The reports were recorded from different snapshot inputs; "
    "matching fields do not show equivalent behavior."
)


def _changes(report):
    changes = report["changes"]
    if not isinstance(changes, list):
        raise TypeError("candidate changes must be a list")
    rows, seen = [], set()
    for change in changes:
        name, before, after = change["name"], change["before"], change["after"]
        if not isinstance(name, str) or name != canonical(name) or name in seen:
            raise ValueError(f"invalid candidate change name: {name!r}")
        if before == after:
            raise ValueError(f"candidate change without a difference: {name}")
        for version in (before, after):
            if version is not None and not (
                    isinstance(version, str) and VERSION.fullmatch(version)
                    and PIN.fullmatch(f"{name}=={version}")):
                raise ValueError(f"invalid version for candidate change {name}")
        seen.add(name)
        rows.append({"name": name, "before": before, "after": after})
    return sorted(rows, key=lambda row: row["name"])


def _recorded(counts, summary, trials):
    """Check the recorded attempt counts against the individual trials."""
    if not isinstance(summary, dict):
        raise TypeError("summary must be an object")
    probes = summary.get("probes")
    if type(probes) is not int or probes != len(trials):
        raise ValueError("summary probe count does not match the recorded trials")
    outcomes = summary["outcomes"]
    if not isinstance(outcomes, dict):
        raise TypeError("summary outcomes must be an object")
    for name, total in counts.items():
        if type(outcomes.get(name)) is not int or outcomes[name] != total:
            raise ValueError(f"summary {name} total does not match the recorded trials")
    return len(trials)


def _attempts(report):
    trials = report["trials"]
    if not isinstance(trials, list):
        raise TypeError("trials must be a list")
    counts = {outcome.value: 0 for outcome in Outcome}
    for trial in trials:
        outcome = trial["outcome"]
        if not isinstance(outcome, str) or outcome not in counts:
            raise ValueError(f"invalid recorded outcome: {outcome!r}")
        counts[outcome] += 1
    return _recorded(counts, report["summary"], trials), counts


def _hashes(report):
    inputs = report["inputs"]
    hashes = {}
    for side in _SIDES:
        value = inputs[f"{side}_sha256"]
        if not isinstance(value, str) or not _SHA256.fullmatch(value):
            raise ValueError(f"invalid recorded {side} snapshot hash")
        hashes[side] = value
    return hashes


def _read(path):
    """Read the fields that reports can be compared on, legacy or versioned."""
    try:
        document = json.loads(path.read_bytes())
    except OSError as exc:
        raise ValueError("cannot read bisect report") from exc
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{_INVALID}: {exc}") from exc
    try:
        report = unwrap(document, mode="bisect")
        if not isinstance(report, dict):
            raise TypeError("report payload must be an object")
        status = report["status"]
        if not isinstance(status, str) or status not in _STATUSES:
            raise ValueError(f"unknown bisect status: {status!r}")
        attempts, outcomes = _attempts(report)
        runtime = report["runtime"]
        if not isinstance(runtime, dict):
            raise TypeError("runtime metadata must be an object")
        return {
            "status": status,
            "candidate_changes": _changes(report),
            "attempts": attempts,
            "outcomes": outcomes,
            "inputs": _hashes(report),
            "runtime": runtime,
        }
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f"{_INVALID}: {exc}") from exc


def _compared(left, right):
    return {"match": left == right, "left": left, "right": right}


def _inputs(left, right):
    compared = _compared(left, right)
    # Tells swapped reports apart from reports on different snapshots.
    compared["swapped"] = (not compared["match"]
                           and left["good"] == right["bad"]
                           and left["bad"] == right["good"])
    return compared


def _runtime(left, right):
    compared = _compared(left, right)
    compared["differences"] = {
        key: [left.get(key), right.get(key)]
        for key in sorted(set(left) | set(right))
        if key not in left or key not in right or left[key] != right[key]
    }
    return compared


def compare_reports(left, right):
    """Compare result status, candidate changes, attempts, inputs and runtime."""
    first, second = _read(left), _read(right)
    fields = {name: _compared(first[name], second[name]) for name in _PLAIN_FIELDS}
    fields["inputs"] = _inputs(first["inputs"], second["inputs"])
    fields["runtime"] = _runtime(first["runtime"], second["runtime"])
    result = {
        "status": "MATCH" if all(field["match"] for field in fields.values()) else "MISMATCH",
        "fields": fields,
    }
    if not fields["inputs"]["match"]:
        result["warning"] = _DIFFERENT_INPUTS
    return result

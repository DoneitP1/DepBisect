"""Compare local snapshot bytes with the hashes in a saved bisect report."""

import hashlib
import json
import re

from .reports import unwrap

_SHA256 = re.compile(r"[0-9a-f]{64}")
_SIDES = ("good", "bad")


def _recorded_hashes(path):
    data = path.read_bytes()
    try:
        inputs = unwrap(json.loads(data), mode="bisect")["inputs"]
        hashes = {side: inputs[f"{side}_sha256"] for side in _SIDES}
        if not all(isinstance(h, str) and _SHA256.fullmatch(h) for h in hashes.values()):
            raise ValueError
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        raise ValueError("invalid bisect report (expected good and bad SHA-256 hashes "
                         "from bisect --json)") from exc
    return hashes


def verify_inputs(report, good, bad):
    """Hash both files as raw bytes, without parsing or running them."""
    recorded = _recorded_hashes(report)
    actual = {side: hashlib.sha256(path.read_bytes()).hexdigest()
              for side, path in zip(_SIDES, (good, bad))}
    result = {}
    for side, other in zip(_SIDES, reversed(_SIDES)):
        matches = actual[side] == recorded[side]
        result[side] = {
            "match": matches,
            "recorded_sha256": recorded[side],
            "actual_sha256": actual[side],
            # Tells swapped arguments apart from a changed file.
            "matches_other_input": not matches and actual[side] == recorded[other],
        }
    return result

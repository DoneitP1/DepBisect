"""Dependency snapshots and bounded delta debugging."""
from dataclasses import dataclass, field
from enum import Enum
from itertools import combinations
import re
import math
from pathlib import Path
from time import monotonic
from typing import Callable

DIST_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?$")
PIN = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?)==([A-Za-z0-9][A-Za-z0-9.+!_-]*)$")
# Public and local version syntax from PEP 440, including the spellings that it normalizes.
VERSION = re.compile(r"""
    v?
    (?:(?P<epoch>[0-9]+)!)?                                                      # epoch
    (?P<release>[0-9]+(?:\.[0-9]+)*)                                             # release
    (?:[-_.]?(?P<pre_l>alpha|a|beta|b|preview|pre|c|rc)[-_.]?(?P<pre_n>[0-9]*))? # pre-release
    (?:-(?P<post_n1>[0-9]+)|[-_.]?(?P<post_l>post|rev|r)[-_.]?(?P<post_n2>[0-9]*))? # post-release
    (?:[-_.]?(?P<dev_l>dev)[-_.]?(?P<dev_n>[0-9]*))?                             # development release
    (?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?                               # local version
""", re.VERBOSE | re.IGNORECASE | re.ASCII)
_PRE_LABELS = {"a": "a", "alpha": "a", "b": "b", "beta": "b", "c": "rc", "pre": "rc", "preview": "rc", "rc": "rc"}

def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()

def pep440_key(version: str):
    """Return a canonical PEP 440 equivalence key, or None if version is invalid."""
    match = VERSION.fullmatch(version)
    if not match:
        return None
    epoch = int(match.group("epoch") or 0)
    release = [int(part) for part in match.group("release").split(".")]
    while release and release[-1] == 0:
        release.pop()
    pre_l = match.group("pre_l")
    pre = (_PRE_LABELS[pre_l.lower()], int(match.group("pre_n") or 0)) if pre_l else None
    post_n1, post_l = match.group("post_n1"), match.group("post_l")
    if post_n1 is not None:
        post = int(post_n1)
    elif post_l is not None:
        post = int(match.group("post_n2") or 0)
    else:
        post = None
    dev_l = match.group("dev_l")
    dev = int(match.group("dev_n") or 0) if dev_l else None
    raw_local = match.group("local")
    local = (
        tuple(int(part) if part.isdigit() else part.lower() for part in re.split(r"[-_.]", raw_local))
        if raw_local is not None
        else None
    )
    return (epoch, tuple(release), pre, post, dev, local)

def read_pins(path: Path, *, data: bytes | None = None) -> dict[str, str]:
    """Read explicit, platform-specific, flat name==version snapshots."""
    if data is None:
        data = path.read_bytes()
    bom_offset = 3 if data.startswith(b"\xef\xbb\xbf") else 0
    try:
        text = data[bom_offset:].decode("utf-8")
    except UnicodeDecodeError as exc:
        offset = bom_offset + exc.start
        line = len((data[bom_offset:offset].decode("utf-8") + "x").splitlines())
        raise ValueError(f"{path.name}:{line}: invalid UTF-8 at byte offset {offset}") from None
    result = {}
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = PIN.fullmatch(line)
        if not match:
            raise ValueError(f"{path}:{number}: expected an exact name==version pin")
        name, version = match.groups()
        name = canonical(name)
        if not VERSION.fullmatch(version):
            raise ValueError(f"{path}:{number}: {name} is not pinned to a valid PEP 440 version")
        if name in result:
            raise ValueError(f"{path}:{number}: duplicate package {name}")
        result[name] = version
    return result

@dataclass(frozen=True)
class Change:
    name: str
    before: str | None
    after: str | None
    def __str__(self):
        return f"{self.name}: {self.before or '(absent)'} -> {self.after or '(absent)'}"

def diff(good, bad) -> tuple[Change, ...]:
    return tuple(Change(name, good.get(name), bad.get(name))
                 for name in sorted(good.keys() | bad.keys())
                 if good.get(name) != bad.get(name))

def apply(good, changes) -> dict[str, str]:
    pins = dict(good)
    for change in changes:
        if change.after is None:
            pins.pop(change.name, None)
        else:
            pins[change.name] = change.after
    return pins

class Outcome(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"

@dataclass
class Trial:
    changes: tuple[Change, ...]
    outcome: Outcome
    reason: str
    duration_seconds: float
    phase: str | None = None
    reason_code: str | None = None
    # Only phases the probe reached; empty for a probe that returns a plain pair.
    phase_seconds: dict[str, float] = field(default_factory=dict)

@dataclass
class Result:
    status: str
    changes: tuple[Change, ...]
    trials: list[Trial]
    one_minimal: bool
    unknown_removals: tuple[str, ...] = ()
    budget_skipped_removals: tuple[str, ...] = ()
    boundary_evidence: str | None = None
    disjoint_search: "DisjointSearch | None" = None
    masked_scan: "MaskedScan | None" = None


@dataclass(frozen=True)
class MaskedScan:
    attempted: int
    unknown: int
    stop_reason: str


@dataclass(frozen=True)
class FailingGroup:
    changes: tuple[Change, ...]
    one_minimal: bool
    unknown_removals: tuple[str, ...]
    budget_skipped_removals: tuple[str, ...]


@dataclass(frozen=True)
class DisjointSearch:
    groups: tuple[FailingGroup, ...]
    remaining_changes: tuple[Change, ...]
    stop_reason: str


def _group(result: Result) -> FailingGroup:
    return FailingGroup(result.changes, result.one_minimal,
                        result.unknown_removals, result.budget_skipped_removals)

def _boundary_evidence(cache: dict, key: tuple[Change, ...]) -> str:
    if key not in cache:
        return "NOT_ATTEMPTED"
    return f"OBSERVED_{cache[key].value}"

class SearchDeadline:
    """Shared monotonic time allowance for the search and its runner."""
    def __init__(self, seconds, *, clock=None):
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("time budget must be a finite number > 0")
        self.seconds = seconds
        self.clock = monotonic if clock is None else clock
        self.started = self.clock()
        self.interrupted = False

    def remaining(self):
        return 0.0 if self.interrupted else max(0.0, self.seconds - (self.clock() - self.started))

    def elapsed(self):
        return max(0.0, self.clock() - self.started)


def _validated_changes(changes) -> tuple[Change, ...]:
    """Require one real before/after difference per package, as diff() produces."""
    changes = tuple(changes)
    seen = set()
    for change in changes:
        if not isinstance(change.name, str) or not DIST_NAME.fullmatch(change.name):
            raise ValueError(f"invalid package name in changes: {change.name!r}")
        name = canonical(change.name)
        if name in seen:
            raise ValueError(f"duplicate change for package {name}")
        if change.before == change.after:
            raise ValueError(f"change for package {name} has no before/after difference")
        seen.add(name)
    return changes


def isolate(changes: tuple[Change, ...], probe: Callable, budget: int = 64, *, repeats: int = 1,
            deadline: SearchDeadline | None = None, find_disjoint: bool = False,
            scan_masked: bool = False) -> Result:
    """Find locally 1-minimal failing subsets under one shared search allowance."""
    if type(budget) is not int or budget < 2:
        raise ValueError("budget must be an integer >= 2")
    if type(repeats) is not int or repeats < 1:
        raise ValueError("repeats must be a positive integer")
    if scan_masked and find_disjoint:
        raise ValueError("scan_masked and find_disjoint are mutually exclusive")
    changes = _validated_changes(changes)
    cache = {}
    trials = []
    def evaluate(candidate):
        key = tuple(candidate)
        if key in cache:
            return cache[key]
        # Reserve a complete repeat group; a partial group cannot establish an outcome.
        if budget - len(trials) < repeats:
            return Outcome.UNKNOWN
        outcomes = []
        for _ in range(repeats):
            if deadline is not None and deadline.remaining() <= 0:
                break
            started = monotonic()
            observation = probe(key)
            outcome, reason = observation
            duration = monotonic() - started
            phase = getattr(observation, "phase", None)
            reason_code = getattr(observation, "reason_code", None)
            # A generic callback might not enforce the deadline itself. A late
            # result is never allowed to establish passing/failing evidence.
            if deadline is not None and deadline.remaining() <= 0:
                outcome, reason, reason_code = Outcome.UNKNOWN, "search time budget exhausted", "time_budget_exhausted"
            trials.append(Trial(key, outcome, reason, duration, phase, reason_code,
                                dict(getattr(observation, "phase_seconds", {}))))
            outcomes.append(outcome)
            if reason_code == "time_budget_exhausted":
                if deadline is not None:
                    deadline.interrupted = True
                break
        if not outcomes:
            return Outcome.UNKNOWN
        aggregate = (outcomes[0] if len(outcomes) == repeats and
                     all(o == outcomes[0] for o in outcomes) else Outcome.UNKNOWN)
        cache[key] = aggregate
        return aggregate

    def reduce_failure(changes):
        current = changes
        granularity = 2
        while (len(current) >= 2 and len(trials) < budget and
               (deadline is None or deadline.remaining() > 0)):
            # Complement reduction catches multi-package interactions.
            size = (len(current) + granularity - 1) // granularity
            smaller = False
            for start in range(0, len(current), size):
                if deadline is not None and deadline.remaining() <= 0:
                    break
                complement = current[:start] + current[start + size:]
                if evaluate(complement) == Outcome.FAIL:
                    current = complement
                    granularity = max(2, granularity - 1)
                    smaller = True
                    break
            if smaller:
                continue
            if granularity >= len(current):
                break
            granularity = min(len(current), granularity * 2)
        # Explicit 1-minimality check: no single removal can still fail.
        # Repeat when one can be removed; unknown/budget -> not verified minimal.
        while True:
            unknown, skipped = [], []
            for i, removed in enumerate(current):
                candidate = current[:i] + current[i+1:]
                outcome = evaluate(candidate)
                if outcome == Outcome.FAIL:
                    current = candidate
                    break
                if outcome == Outcome.UNKNOWN:
                    # Only real probes populate the cache, including UNKNOWN results.
                    if candidate in cache:
                        unknown.append(removed.name)
                    else:
                        skipped.append(removed.name)
            else:
                verified = not unknown and not skipped
                return Result("FOUND" if verified else "PARTIAL", current, trials, verified,
                              tuple(unknown), tuple(skipped))

    def scan_passing_update(result):
        attempted = unknown = 0
        # Never materialize the power set. Smaller subsets come first, so all
        # single removals of the first failure already have cached evidence.
        subsets = (subset for size in range(1, len(changes))
                   for subset in combinations(changes, size))
        for subset in subsets:
            outcome = evaluate(subset)
            if subset in cache:
                attempted += 1
                if outcome == Outcome.FAIL:
                    result = reduce_failure(subset)
                    result.boundary_evidence = _boundary_evidence(cache, changes)
                    reason = "FAILURE_FOUND"
                    break
                if outcome == Outcome.UNKNOWN:
                    unknown += 1
            if deadline is not None and (deadline.interrupted or deadline.remaining() <= 0):
                reason = "TIME_BUDGET_EXHAUSTED"
                break
            if subset not in cache:
                reason = "BUDGET_EXHAUSTED"
                break
        else:
            reason = "ALL_SUBSETS_TESTED"
        result.masked_scan = MaskedScan(attempted, unknown, reason)
        return result

    def finish(result):
        if find_disjoint:
            groups = []
            residual = tuple(changes)
            current = result
            while current.status in ("FOUND", "PARTIAL"):
                groups.append(_group(current))
                if not current.one_minimal:
                    reason = ("TIME_BUDGET_EXHAUSTED" if deadline is not None and
                              deadline.remaining() <= 0 else "GROUP_NOT_VERIFIED")
                    break
                used = set(current.changes)
                residual = tuple(change for change in residual if change not in used)
                if not residual:
                    reason = "RESIDUAL_EMPTY"
                    break
                outcome = evaluate(residual)
                if outcome != Outcome.FAIL:
                    if deadline is not None and deadline.remaining() <= 0 and outcome == Outcome.UNKNOWN:
                        reason = "TIME_BUDGET_EXHAUSTED"
                    elif residual not in cache:
                        reason = "BUDGET_EXHAUSTED"
                    else:
                        reason = "RESIDUAL_" + outcome.value
                    break
                current = reduce_failure(residual)
            else:
                reason = ("TIME_BUDGET_EXHAUSTED" if deadline is not None and
                          deadline.remaining() <= 0 else "FIRST_FAILURE_NOT_ESTABLISHED")
            result.disjoint_search = DisjointSearch(tuple(groups), residual, reason)
        return result

    if evaluate(()) != Outcome.PASS:
        return finish(Result(
            "BASELINE_NOT_PASSING",
            (),
            trials,
            False,
            boundary_evidence=_boundary_evidence(cache, ()),
        ))
    if not changes:
        return finish(Result("NO_CHANGES", (), trials, False))
    full = evaluate(changes)
    if full != Outcome.FAIL:
        result = Result(
            "REGRESSION_NOT_REPRODUCED",
            (),
            trials,
            False,
            boundary_evidence=_boundary_evidence(cache, changes),
        )
        if scan_masked and full == Outcome.PASS:
            return scan_passing_update(result)
        return finish(result)
    return finish(reduce_failure(changes))

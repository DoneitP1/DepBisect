"""Dependency snapshots and bounded delta debugging."""
from dataclasses import dataclass, field
from enum import Enum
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
    (?:[0-9]+!)?                                               # epoch
    [0-9]+(?:\.[0-9]+)*                                        # release
    (?:[-_.]?(?:alpha|a|beta|b|preview|pre|c|rc)[-_.]?[0-9]*)?  # pre-release
    (?:-[0-9]+|[-_.]?(?:post|rev|r)[-_.]?[0-9]*)?              # post-release
    (?:[-_.]?dev[-_.]?[0-9]*)?                                 # development release
    (?:\+[a-z0-9]+(?:[-_.][a-z0-9]+)*)?                        # local version
""", re.VERBOSE | re.IGNORECASE | re.ASCII)
def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()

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
    atomic_groups: tuple[tuple[str, ...], ...] = ()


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


def validate_atomic_groups(groups, changes=None):
    """Normalize disjoint groups against the changes in the search scope."""
    if not groups:
        return ()
    available = {canonical(c.name) for c in changes} if changes is not None else None
    seen = set()
    normalized = []
    for group in groups:
        if isinstance(group, str):
            raise ValueError("expected a sequence of package names per atomic group")
        members = []
        for raw in group:
            if not isinstance(raw, str) or not DIST_NAME.fullmatch(raw):
                raise ValueError(f"invalid atomic group member: {raw!r}")
            name = canonical(raw)
            if available is not None and name not in available:
                raise ValueError(f"atomic group has no in-scope change for {name}")
            if name in seen:
                raise ValueError(f"duplicate atomic group member: {name}")
            members.append(name)
            seen.add(name)
        if len(members) < 2:
            raise ValueError("an atomic group needs at least two members")
        normalized.append(tuple(sorted(members)))
    return tuple(sorted(normalized))


def isolate(changes: tuple[Change, ...], probe: Callable, budget: int = 64, *, repeats: int = 1,
            deadline: SearchDeadline | None = None, find_disjoint: bool = False,
            atomic_groups=()) -> Result:
    """Find a locally 1-minimal failure, removing each atomic group as a unit.

    Probes always receive flat changes. Removal evidence labels grouped names
    with '+', which cannot occur in a distribution name.
    """
    if type(budget) is not int or budget < 2:
        raise ValueError("budget must be an integer >= 2")
    if type(repeats) is not int or repeats < 1:
        raise ValueError("repeats must be a positive integer")
    changes = _validated_changes(changes)
    atomic_groups = validate_atomic_groups(atomic_groups, changes)
    membership = {name: "+".join(group) for group in atomic_groups for name in group}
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
        # Partition by first occurrence, but preserve the original flat order
        # for probes, cache hits and exports even for interleaved groups.
        current = changes
        if membership:
            labels = tuple(membership.get(canonical(c.name), c.name) for c in changes)
            current = tuple(dict.fromkeys(labels))

        def expand(units):
            if not membership:
                return units
            selected = set(units)
            return tuple(c for c, label in zip(changes, labels) if label in selected)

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
                if evaluate(expand(complement)) == Outcome.FAIL:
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
                flat = expand(candidate)
                outcome = evaluate(flat)
                if outcome == Outcome.FAIL:
                    current = candidate
                    break
                if outcome == Outcome.UNKNOWN:
                    # Only real probes populate the cache, including UNKNOWN results.
                    label = removed if membership else removed.name
                    if flat in cache:
                        unknown.append(label)
                    else:
                        skipped.append(label)
            else:
                verified = not unknown and not skipped
                return Result("FOUND" if verified else "PARTIAL", expand(current), trials, verified,
                              tuple(unknown), tuple(skipped))

    def finish(result):
        result.atomic_groups = atomic_groups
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
    if evaluate(changes) != Outcome.FAIL:
        return finish(Result(
            "REGRESSION_NOT_REPRODUCED",
            (),
            trials,
            False,
            boundary_evidence=_boundary_evidence(cache, tuple(changes)),
        ))
    return finish(reduce_failure(changes))

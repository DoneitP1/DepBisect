"""Dependency snapshots and bounded delta debugging."""
from dataclasses import dataclass
from enum import Enum
import re
from pathlib import Path
from time import monotonic
from typing import Callable

PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)==([A-Za-z0-9][A-Za-z0-9.+!_-]*)$")
def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()

def read_pins(path: Path) -> dict[str, str]:
    """Read explicit, platform-specific, flat name==version snapshots."""
    result = {}
    for number, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = PIN.fullmatch(line)
        if not match:
            raise ValueError(f"{path}:{number}: expected an exact name==version pin")
        name, version = match.groups()
        name = canonical(name)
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

@dataclass
class Result:
    status: str
    changes: tuple[Change, ...]
    trials: list[Trial]
    one_minimal: bool

def isolate(changes: tuple[Change, ...], probe: Callable, budget: int = 64) -> Result:
    """Find a locally 1-minimal failing subset; unknown is never treated as pass."""
    if budget < 2:
        raise ValueError("budget must be >= 2")
    cache = {}
    trials = []
    def evaluate(candidate):
        key = tuple(candidate)
        if key in cache:
            return cache[key]
        if len(trials) >= budget:
            return Outcome.UNKNOWN
        started = monotonic()
        outcome, reason = probe(key)
        duration = monotonic() - started
        cache[key] = outcome
        trials.append(Trial(key, outcome, reason, duration))
        return outcome

    if evaluate(()) != Outcome.PASS:
        return Result("BASELINE_NOT_PASSING", (), trials, False)
    if not changes:
        return Result("NO_CHANGES", (), trials, False)
    if evaluate(changes) != Outcome.FAIL:
        return Result("REGRESSION_NOT_REPRODUCED", (), trials, False)
    current = changes
    granularity = 2
    while len(current) >= 2 and len(trials) < budget:
        # Complement reduction catches multi-package interactions.
        size = (len(current) + granularity - 1) // granularity
        smaller = False
        for start in range(0, len(current), size):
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
        outcomes = []
        for i in range(len(current)):
            candidate = current[:i] + current[i+1:]
            outcome = evaluate(candidate)
            if outcome == Outcome.FAIL:
                current = candidate
                break
            outcomes.append(outcome)
        else:
            verified = all(o == Outcome.PASS for o in outcomes)
            return Result("FOUND" if verified else "PARTIAL", current, trials, verified)


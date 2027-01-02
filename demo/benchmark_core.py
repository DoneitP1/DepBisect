"""Offline, deterministic benchmarks for the pure delta-debugging core."""
from statistics import median
from time import perf_counter

from depbisect.core import Change, Outcome, isolate

SIZES = (16, 64, 256)
BUDGETS = (8, 4096)
PATTERNS = ("sparse", "dense")


def measure_case(size, pattern, budget):
    changes = tuple(Change(f"package-{i:04d}", "1", "2") for i in range(size))
    pair = {changes[size // 4], changes[3 * size // 4]}
    calls = []

    def fails(candidate):
        if pattern == "sparse":
            return pair.issubset(candidate)
        # Many subsets can fail, but each minimal failing subset is large.
        return len(candidate) >= size // 2

    def probe(candidate):
        outcome = Outcome.FAIL if fails(candidate) else Outcome.PASS
        calls.append((candidate, outcome))
        return outcome, "synthetic oracle"

    started = perf_counter()
    result = isolate(changes, probe, budget=budget)
    elapsed = perf_counter() - started
    # Trial durations measure actual callbacks. Subtract them to estimate
    # search overhead, including bookkeeping and the measurement itself.
    overhead = max(0.0, elapsed - sum(t.duration_seconds for t in result.trials))

    if [(t.changes, t.outcome) for t in result.trials] != calls:
        raise AssertionError("trial evidence differs from actual probes")
    if len({candidate for candidate, _ in calls}) != len(calls):
        raise AssertionError("duplicate probe")
    if len(calls) > budget:
        raise AssertionError("probe budget exceeded")
    observed = dict(calls)
    if (result.status not in {"FOUND", "PARTIAL"} or
            observed.get(result.changes) != Outcome.FAIL):
        raise AssertionError("expected an observed failing candidate")
    if result.one_minimal:
        for i in range(len(result.changes)):
            removal = result.changes[:i] + result.changes[i + 1:]
            if observed.get(removal) != Outcome.PASS:
                raise AssertionError("minimality lacks observed removal evidence")
    return result, calls, overhead


def main():
    print("size pattern budget probes status candidate reducer_ms (median of 5)")
    for size in SIZES:
        for pattern in PATTERNS:
            for budget in BUDGETS:
                first, calls, first_overhead = measure_case(size, pattern, budget)
                timings = [first_overhead]
                for _ in range(4):
                    result, repeated_calls, overhead = measure_case(size, pattern, budget)
                    if (repeated_calls != calls or result.status != first.status or
                            result.changes != first.changes):
                        raise AssertionError("non-deterministic search evidence")
                    timings.append(overhead)
                print(f"{size:4} {pattern:7} {budget:6} {len(calls):6} "
                      f"{first.status:7} {len(first.changes):9} "
                      f"{median(timings) * 1000:10.3f}")


if __name__ == "__main__":
    main()

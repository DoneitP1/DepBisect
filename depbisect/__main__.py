import argparse
from dataclasses import asdict
import json
import math
import platform
from pathlib import Path
import sys
from time import monotonic
from collections import Counter
from . import __version__
from .core import apply, diff, isolate, Outcome
from .lockfiles import INPUT_FORMATS, read_snapshot_with_hash, validate_pair, validate_snapshot
from .runner import Runner

def _next_step(result):
    if result.status == "PARTIAL":
        steps = []
        if result.budget_skipped_removals:
            steps.append("Increase the probe budget to test the skipped removals.")
        if result.unknown_removals:
            steps.append("Check the UNKNOWN trial reasons before rerunning.")
        return " ".join(steps)

    return {
        "FOUND": "Confirm the candidate change set in the original project, then pin or report the affected versions.",
        "BASELINE_NOT_PASSING": "Verify the known-good snapshot, wheel availability and test command before bisecting.",
        "REGRESSION_NOT_REPRODUCED": "Verify that the bad snapshot fails with the same test command; inspect unknown outcomes.",
        "NO_CHANGES": "The package pins are identical; compare other changes such as Python, code or configuration.",
    }[result.status]


def _with_progress(probe, budget):
    # isolate calls the probe only for cache misses within budget.
    count = 0

    def run(changes):
        nonlocal count
        count += 1
        label = f"Probe {count}/{budget} (changes={len(changes)})"
        print(f"{label} started", file=sys.stderr, flush=True)
        outcome, reason = probe(changes)
        print(f"{label} {outcome.value}: {reason}", file=sys.stderr, flush=True)
        return outcome, reason

    return run


def _validate_execution_args(parser, args):
    if not args.execute:
        parser.error(f"{args.mode} executes trusted code; pass --execute only after reviewing it")
    if not args.allow_index and args.wheelhouse is None:
        parser.error("provide --wheelhouse (offline) or explicitly opt into --allow-index")
    if args.wheelhouse and not args.wheelhouse.is_dir():
        parser.error("--wheelhouse must be a directory")
    if not args.project.is_dir() or args.project.resolve() == Path(args.project.anchor or "/"):
        parser.error("--project must be a dedicated project directory")
    invalid_timeout = not math.isfinite(args.timeout) or args.timeout <= 0
    if args.mode == "bisect" and (args.budget < 2 or invalid_timeout):
        parser.error("budget must be >= 2 and timeout must be a finite number > 0")
    elif invalid_timeout:
        parser.error("timeout must be a finite number > 0")
    if args.mode == "bisect" and args.repeats < 1:
        parser.error("repeats must be a positive integer")


def _runtime(args):
    return {
        "depbisect_version": __version__,
        "python_version": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "os": platform.system(),
        "architecture": platform.machine(),
        "index_mode": "allow-index" if args.allow_index else "offline",
    }


_UV_PROJECTION_NOTE = (
    "The uv locks are projected to package name/version pins, not uv sync or hash-verified installs."
)


def _add_report_options(parser):
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--report-version", type=int, choices=(1,),
                        help="wrap --json output in a versioned report (default: unversioned)")


def _print_json(args, payload):
    if args.report_version is not None:
        payload = {"report_version": args.report_version, "mode": args.mode, "payload": payload}
    print(json.dumps(payload, indent=2))


def _probe_one(parser, args, extra):
    snapshot, digest = read_snapshot_with_hash(args.snapshot, input_format=args.input_format)
    validate_snapshot(snapshot)
    _validate_execution_args(parser, args)
    runner = Runner(snapshot.pins, args.project, args.wheelhouse, args.test + extra,
                    args.timeout, args.allow_index)
    started = monotonic()
    outcome, reason = runner(())
    duration = monotonic() - started
    report = {
        "status": outcome.value,
        "reason": reason,
        "probes": 1,
        "duration_seconds": duration,
        "inputs": {"snapshot_sha256": digest, "snapshot": snapshot.metadata()},
    }
    if snapshot.format == "uv":
        report["reproducibility_note"] = _UV_PROJECTION_NOTE
    if args.json:
        report["runtime"] = _runtime(args)
        _print_json(args, report)
    else:
        print(f"Status: {outcome.value} | probes: 1 | probe time: {duration:.2f}s")
        print(f"Reason: {reason}")
        if "reproducibility_note" in report:
            print(report["reproducibility_note"])
    return {Outcome.PASS: 0, Outcome.FAIL: 1, Outcome.UNKNOWN: 2}[outcome]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Isolate dependency regressions with reproducible tests.")
    parser.add_argument("--version", action="version", version=f"DepBisect {__version__}")
    sub = parser.add_subparsers(dest="mode", required=True)
    for name in ("diff", "bisect"):
        p = sub.add_parser(name)
        p.add_argument("good", type=Path, help="known-good flat pins or .lock (uv) snapshot")
        p.add_argument("bad", type=Path, help="known-bad flat pins or .lock (uv) snapshot")
        p.add_argument("--input-format", choices=INPUT_FORMATS, default="auto",
                       help="format of both input snapshots (default: auto; .lock means uv, otherwise flat)")
        _add_report_options(p)
        if name == "diff":
            p.add_argument("--detailed", action="store_true",
                           help="show dependency roles on each side (unknown for flat pins)")
        if name == "bisect":
            p.add_argument("--project", type=Path, required=True)
            p.add_argument("--wheelhouse", type=Path)
            p.add_argument("--allow-index", action="store_true")
            p.add_argument("--execute", action="store_true", help="explicitly authorize trusted code execution")
            p.add_argument("--write-candidate", type=Path, metavar="FILE",
                           help="export observed failing pins to a new flat snapshot (FOUND or PARTIAL)")
            p.add_argument("--budget", type=int, default=64)
            p.add_argument("--repeats", type=int, default=1,
                           help="run each candidate N times; mixed/UNKNOWN results are UNKNOWN (default: 1)")
            p.add_argument("--progress", action="store_true", help="show live probe progress on stderr")
            p.add_argument("--timeout", type=float, default=120)
            p.add_argument("--test", nargs="+", required=True,
                           help="test executable and arguments; 0=pass, 1=fail, other=unknown; use -- before dash-prefixed test args")
    p = sub.add_parser("probe")
    p.add_argument("snapshot", type=Path, help="flat pins or uv snapshot to probe once")
    p.add_argument("--input-format", choices=INPUT_FORMATS, default="auto",
                   help="snapshot format (default: auto; .lock means uv, otherwise flat)")
    _add_report_options(p)
    p.add_argument("--project", type=Path, required=True)
    p.add_argument("--wheelhouse", type=Path)
    p.add_argument("--allow-index", action="store_true")
    p.add_argument("--execute", action="store_true", help="explicitly authorize trusted code execution")
    p.add_argument("--timeout", type=float, default=120)
    p.add_argument("--test", nargs="+", required=True,
                   help="test executable and arguments; 0=pass, 1=fail, other=unknown; use -- before dash-prefixed test args")
    argv = list(sys.argv[1:] if argv is None else argv)
    extra = []
    if "--" in argv:
        split = argv.index("--")
        extra = argv[split+1:]
        argv = argv[:split]
    args = parser.parse_args(argv)
    if args.report_version is not None and not args.json:
        parser.error("--report-version requires --json")
    try:
        if args.mode == "probe":
            return _probe_one(parser, args, extra)
        good_snapshot, good_sha256 = read_snapshot_with_hash(args.good, input_format=args.input_format)
        bad_snapshot, bad_sha256 = read_snapshot_with_hash(args.bad, input_format=args.input_format)
        validate_pair(good_snapshot, bad_snapshot, executing=args.mode == "bisect")
        good, bad = good_snapshot.pins, bad_snapshot.pins
        if args.mode == "diff" and args.detailed:
            changes = good_snapshot.detailed_diff(bad_snapshot)
        else:
            changes = diff(good, bad)
        if args.mode == "diff":
            if extra:
                parser.error("unexpected test arguments")
            if args.json:
                _print_json(args, [asdict(c) for c in changes])
            else:
                print(f"Snapshots: {good_snapshot.format} ({len(good)} packages) -> {bad_snapshot.format} ({len(bad)} packages)")
                print("\n".join(map(str, changes)) or "No dependency changes")
            return 0
        _validate_execution_args(parser, args)
        if args.write_candidate is not None:
            target = args.write_candidate
            if target.exists() or target.is_symlink():
                parser.error("--write-candidate must name a new file; existing files are not overwritten")
            if not target.parent.is_dir():
                parser.error("--write-candidate parent directory must exist")
        runner = Runner(good, args.project, args.wheelhouse, args.test + extra,
                        args.timeout, args.allow_index)
        probe = _with_progress(runner, args.budget) if args.progress else runner
        result = isolate(changes, probe, args.budget, repeats=args.repeats)
        report = asdict(result)
        if args.json:
            report["runtime"] = _runtime(args)
        report["inputs"] = {
            "good_sha256": good_sha256,
            "bad_sha256": bad_sha256,
            "good_snapshot": good_snapshot.metadata(),
            "bad_snapshot": bad_snapshot.metadata(),
        }
        counts = Counter(trial.outcome.value for trial in result.trials)
        report["summary"] = {
            "candidate_changes": len(changes),
            "budget": args.budget,
            "probes": len(result.trials),
            "total_probe_seconds": math.fsum(t.duration_seconds for t in result.trials),
            "outcomes": {outcome: counts[outcome] for outcome in ("PASS", "FAIL", "UNKNOWN")},
            "unknown_reasons": dict(Counter(
                trial.reason for trial in result.trials if trial.outcome.value == "UNKNOWN"
            )),
        }
        if args.repeats > 1:
            # Core records every execution, grouped contiguously by candidate.
            groups = []
            for start in range(0, len(result.trials), args.repeats):
                attempts = result.trials[start:start + args.repeats]
                outcomes = [t.outcome for t in attempts]
                aggregate = outcomes[0] if all(o == outcomes[0] for o in outcomes) else Outcome.UNKNOWN
                groups.append({
                    "changes": [asdict(c) for c in attempts[0].changes],
                    "outcome": aggregate.value,
                    "trial_indices": list(range(start, start + len(attempts))),
                })
            report["repeated_candidates"] = groups
            report["summary"]["repeats"] = args.repeats
            report["summary"]["remaining_budget"] = args.budget - len(result.trials)
        report["next_step"] = _next_step(result)
        if args.repeats > 1 and result.status != "FOUND":
            report["next_step"] += " Inspect repeated candidate outcomes and allow sufficient budget for all repetitions."
        if good_snapshot.format == "uv":
            report["reproducibility_note"] = _UV_PROJECTION_NOTE
        if args.write_candidate is not None:
            # Only export a candidate that actually failed, never a boundary
            # failure or a candidate inferred from unknown test outcomes.
            observed_failure = result.status in ("FOUND", "PARTIAL") and any(
                trial.changes == result.changes and trial.outcome == Outcome.FAIL
                for trial in result.trials
            )
            if observed_failure:
                pins = apply(good, result.changes)
                # Exclusive creation also protects against a target created
                # while probes were running, including a dangling symlink.
                with args.write_candidate.open("x", encoding="utf-8", newline="\n") as stream:
                    stream.write("".join(f"{name}=={version}\n" for name, version in sorted(pins.items())))
                report["candidate_export"] = {
                    "status": "WRITTEN",
                    "package_count": len(pins),
                    "one_minimal": result.one_minimal,
                    "format": "flat-pins",
                }
            else:
                report["candidate_export"] = {
                    "status": "NOT_WRITTEN",
                    "reason": "no observed failing candidate available",
                }
        if args.json:
            _print_json(args, report)
        else:
            print(f"Status: {result.status} | probes: {len(result.trials)} | verified 1-minimal: {result.one_minimal}"
                  f" | probe time: {report['summary']['total_probe_seconds']:.2f}s")
            print(
                "Outcomes: " + ", ".join(f"{outcome}={count}" for outcome, count in report["summary"]["outcomes"].items())
            )
            if args.repeats > 1:
                aggregates = Counter(g["outcome"] for g in report["repeated_candidates"])
                print(f"Repeats: {args.repeats}; candidate outcomes: " +
                      ", ".join(f"{o}={aggregates[o]}" for o in ("PASS", "FAIL", "UNKNOWN")))
            for change in result.changes:
                print(f"  {change}")
            if result.unknown_removals:
                print("Removals returning UNKNOWN: " + ", ".join(result.unknown_removals))
            if result.budget_skipped_removals:
                print("Removals skipped (budget exhausted): " + ", ".join(result.budget_skipped_removals))
            for trial in result.trials:
                print(f"  {trial.outcome.value:7} [{', '.join(c.name for c in trial.changes) or 'baseline'}] "
                      f"{trial.reason} ({trial.duration_seconds:.2f}s)")
            print(f"Next: {report['next_step']}")
            if "candidate_export" in report:
                export = report["candidate_export"]
                if export["status"] == "WRITTEN":
                    print(f"Candidate snapshot: {args.write_candidate} ({export['package_count']} pins; "
                          f"verified 1-minimal: {export['one_minimal']})")
                else:
                    print(f"Candidate snapshot not written: {export['reason']}")
            if "reproducibility_note" in report:
                print(report["reproducibility_note"])
        return 0 if result.status == "FOUND" else 2
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
if __name__ == "__main__":
    raise SystemExit(main())

import argparse
from contextlib import nullcontext
from dataclasses import asdict
import hashlib
import json
import math
import platform
from pathlib import Path
import sys
from time import monotonic
from collections import Counter
from . import __version__
from .compare import compare_reports
from .core import DIST_NAME, Outcome, SearchDeadline, Trial, apply, canonical, diff, isolate
from .lockfiles import (
    INPUT_FORMATS,
    _decode_snapshot,
    read_snapshot_with_hash,
    validate_pair,
    validate_snapshot,
)
from .runner import ExitCodePolicy, ProbeResult, Runner, inspect_python
from .summary import summarize
from .verify import verify_inputs
from .reports import REPORT_VERSION, envelope

# Categories in --json-errors output. They are part of the interface, so don't rename them.
_USAGE = "usage"
_PATH = "path"
_SNAPSHOT = "snapshot"


class _InputError(Exception):
    def __init__(self, parser, message, category):
        super().__init__(message)
        self.parser = parser
        self.category = category


class _Parser(argparse.ArgumentParser):
    """Leave reporting an error to main, which knows the requested format."""

    def error(self, message, category=_USAGE):
        raise _InputError(self, message, category)


def _package_name(value):
    if not DIST_NAME.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a package name")
    return canonical(value)


def _load_cli_snapshot(parser, argument, input_format):
    # Keep the spelling of the CLI argument until this point: './-' is a file.
    if argument == "-":
        if input_format == "auto":
            parser.error("stdin snapshots need an explicit flat or uv input format")
        stream = getattr(sys.stdin, "buffer", None)
        if stream is None:
            parser.error("standard input is unavailable", _PATH)
        return _decode_snapshot(stream.read(), Path("<stdin>"), input_format)
    return read_snapshot_with_hash(Path(argument), input_format=input_format)


def _parse_codes(text):
    items = text.split(",")
    if not all(item.isascii() and item.isdecimal() and len(item) <= 3
               and int(item) <= 255 for item in items):
        raise argparse.ArgumentTypeError("enter comma-separated integers from 0 to 255")
    return tuple(map(int, items))


def _add_exit_options(parser):
    parser.add_argument("--pass-codes", type=_parse_codes, default=None, metavar="CODES",
                        help="replace passing test exit code set (default 0)")
    parser.add_argument("--fail-codes", type=_parse_codes, default=None, metavar="CODES",
                        help="replace failing test exit code set (default 1)")


def _exit_policy(args):
    return ExitCodePolicy(args.pass_codes if args.pass_codes is not None else (0,),
                          args.fail_codes if args.fail_codes is not None else (1,))


def _next_step(result, *, scoped=False, time_exhausted=False):
    if time_exhausted and result.status in ("PARTIAL", "BASELINE_NOT_PASSING", "REGRESSION_NOT_REPRODUCED"):
        return "Search stopped at the time budget; increase --time-budget or lower --repeats. Inspect any UNKNOWN trials."
    if result.masked_scan and result.status == "REGRESSION_NOT_REPRODUCED":
        scan = result.masked_scan
        if scan.stop_reason == "BUDGET_EXHAUSTED":
            return "Some subsets were not tested. Increase --budget or lower --repeats."
        if scan.unknown:
            return "Inspect UNKNOWN subsets before concluding that all combinations passed."
        return "Every tested combination of the selected changes passed. Check the test and scope."
    if scoped and result.status == "REGRESSION_NOT_REPRODUCED":
        if result.boundary_evidence == "NOT_ATTEMPTED":
            return "The selected changes were not attempted. Increase --budget or lower --repeats."
        return "Check the selected changes and any UNKNOWN outcomes, or omit --include to try all changes."
    if result.status == "PARTIAL":
        steps = []
        if result.budget_skipped_removals:
            steps.append("Increase the probe budget to test the skipped removals.")
        if result.unknown_removals:
            steps.append("Check the UNKNOWN trial reasons before rerunning.")
        return " ".join(steps)

    if result.status == "BASELINE_NOT_PASSING" and result.boundary_evidence == "NOT_ATTEMPTED":
        return "Baseline was not attempted because the probe budget is smaller than --repeats; increase --budget or lower --repeats."
    if result.status == "REGRESSION_NOT_REPRODUCED" and result.boundary_evidence == "NOT_ATTEMPTED":
        return "Bad snapshot was not attempted because remaining probe budget is smaller than --repeats; increase --budget or lower --repeats."

    return {
        "FOUND": "Confirm the candidate change set in the original project, then pin or report the affected versions.",
        "BASELINE_NOT_PASSING": "Verify the known-good snapshot, wheel availability and test command before bisecting.",
        "REGRESSION_NOT_REPRODUCED": "Verify that the bad snapshot fails with the same test command; inspect unknown outcomes.",
        "NO_CHANGES": "The package pins are identical; compare other changes such as Python, code or configuration.",
    }[result.status]


def _with_progress(probe, budget, deadline=None):
    # isolate calls the probe only for cache misses within budget.
    count = 0

    def run(changes):
        nonlocal count
        count += 1
        label = f"Probe {count}/{budget} (changes={len(changes)})"
        print(f"{label} started", file=sys.stderr, flush=True)
        observation = probe(changes)
        if deadline is not None and deadline.remaining() <= 0:
            observation = ProbeResult(Outcome.UNKNOWN, "search time budget exhausted",
                                      getattr(observation, "phase", None), "time_budget_exhausted",
                                      getattr(observation, "phase_seconds", None))
        outcome, reason = observation
        print(f"{label} {outcome.value}: {reason}", file=sys.stderr, flush=True)
        return observation

    return run


def _pep440_changes(good, bad, changes, detailed):
    try:
        from packaging.version import InvalidVersion, Version
    except ImportError:
        raise ValueError("--pep440 needs packaging; install depbisect-cli[pep440]") from None

    def versions(snapshot):
        result = {}
        for name, pin in snapshot.pins.items():
            try:
                result[name] = Version(pin)
            except InvalidVersion:
                raise ValueError(f"invalid PEP 440 version in {name}=={pin}") from None
        return result

    # Validate both complete inputs, including unchanged and one-sided pins.
    before, after = versions(good), versions(bad)
    compare_roles = detailed and good.direct_dependencies is not None and bad.direct_dependencies is not None
    return tuple(change for change in changes
                 if before.get(change.name) != after.get(change.name)
                 or (compare_roles and change.before_role != change.after_role))


def _validate_checkpoint(parser, args):
    if args.save_checkpoint is None and args.resume is None:
        if args.project_id is not None or args.oracle_id is not None:
            parser.error("--project-id and --oracle-id require --save-checkpoint or --resume")
        return
    if not all(value and value.strip() for value in (args.project_id, args.oracle_id)):
        parser.error("checkpoints require both --project-id and --oracle-id")
    if args.resume is not None and (args.resume.is_symlink() or not args.resume.is_file()):
        parser.error("--resume must name a regular checkpoint file", _PATH)
    if args.save_checkpoint is not None:
        _check_output(parser, "--save-checkpoint", args.save_checkpoint)
        for other in (args.write_candidate, args.save_report):
            if other is not None and other.resolve() == args.save_checkpoint.resolve():
                parser.error("--save-checkpoint must have its own output file", _PATH)
    for path in (args.resume, args.save_checkpoint):
        if path is not None and any(path.resolve().is_relative_to(folder.resolve())
                                    for folder in (args.project, args.wheelhouse) if folder is not None):
            parser.error("keep checkpoints outside the project and wheelhouse", _PATH)


def _validate_execution_args(parser, args):
    if args.save_report is not None:
        _check_output(parser, "--save-report", args.save_report)
    if not args.execute:
        parser.error(f"{args.mode} executes trusted code; pass --execute only after reviewing it")
    if not args.allow_index and args.wheelhouse is None:
        parser.error("provide --wheelhouse (offline) or explicitly opt into --allow-index")
    if args.wheelhouse and not args.wheelhouse.is_dir():
        parser.error("--wheelhouse must be a directory", _PATH)
    if not args.project.is_dir() or args.project.resolve() == Path(args.project.anchor or "/"):
        parser.error("--project must be a dedicated project directory", _PATH)
    try:
        _exit_policy(args)
    except ValueError as exc:
        parser.error(str(exc))
    invalid_timeout = not math.isfinite(args.timeout) or args.timeout <= 0
    if args.mode == "bisect" and (args.budget < 2 or invalid_timeout):
        parser.error("budget must be >= 2 and timeout must be a finite number > 0")
    elif invalid_timeout:
        parser.error("timeout must be a finite number > 0")
    if args.repeats < 1:
        parser.error("repeats must be a positive integer")
    if args.mode == "bisect" and args.time_budget is not None and (
        not math.isfinite(args.time_budget) or args.time_budget <= 0
    ):
        parser.error("time budget must be a finite number > 0")


def _prepare_runner(parser, args, extra, snapshot, bad=None):
    options = {"project_subdir": args.project_subdir}
    if args.exclude_dir:
        options["exclude_dirs"] = args.exclude_dir
    if args.temp_root is not None:
        options["temp_root"] = args.temp_root
    if args.pass_codes is not None or args.fail_codes is not None:
        options["exit_policy"] = _exit_policy(args)
    info = selected = None
    if args.python is not None:
        options["python"] = args.python.absolute()
        try:
            info, selected = inspect_python(options["python"], args.timeout,
                                            temp_root=args.temp_root)
        except ValueError as exc:
            parser.error(str(exc), _PATH)
    if bad is None:
        validate_snapshot(snapshot, python_info=info)
    else:
        validate_pair(snapshot, bad, executing=True, python_info=info)
    try:
        runner = Runner(snapshot.pins, args.project, args.wheelhouse, args.test + extra,
                        args.timeout, args.allow_index, **options)
    except ValueError as exc:
        parser.error(str(exc), _PATH)
    return runner, selected


def _runtime(args, selected):
    return {
        "depbisect_version": __version__,
        **(selected or {
            "python_version": platform.python_version(),
            "python_implementation": platform.python_implementation(),
            "os": platform.system(),
            "architecture": platform.machine(),
        }),
        "index_mode": "allow-index" if args.allow_index else "offline",
        **(_exit_policy(args).metadata()
           if args.pass_codes is not None or args.fail_codes is not None else {}),
    }


def _phase_totals(trials):
    """Sum only phases reached by actual probes, including measured zeros."""
    samples = {}
    for trial in trials:
        for phase, seconds in trial.phase_seconds.items():
            samples.setdefault(phase, []).append(seconds)
    return {phase: math.fsum(values) for phase, values in samples.items()}


def _repeated_candidate(attempts, start, repeats=None):
    """Summarize the recorded trials in one complete repeat group."""
    counts = Counter(t.outcome for t in attempts)
    if repeats is not None and len(attempts) < repeats:
        aggregate, reason = Outcome.UNKNOWN, "TIME_BUDGET_EXHAUSTED"
    elif counts[Outcome.UNKNOWN]:
        aggregate, reason = Outcome.UNKNOWN, "UNKNOWN_ATTEMPT"
    elif len(counts) > 1:
        aggregate, reason = Outcome.UNKNOWN, "MIXED_OUTCOMES"
    else:
        aggregate, reason = attempts[0].outcome, "UNANIMOUS"
    return {
        "changes": [asdict(c) for c in attempts[0].changes],
        "outcome": aggregate.value,
        "reason": reason,
        "attempts": len(attempts),
        "outcomes": {outcome.value: counts[outcome] for outcome in Outcome},
        "total_probe_seconds": math.fsum(t.duration_seconds for t in attempts),
        "trial_indices": list(range(start, start + len(attempts))),
    }


_UV_PROJECTION_NOTE = (
    "The uv locks are projected to package name/version pins, not uv sync or hash-verified installs."
)


def _capture(excluded=()):
    from importlib.metadata import distributions
    from .core import DIST_NAME, PIN, read_pins

    lines = []
    for dist in distributions():
        fields = dist.metadata
        name = fields.get("Name", "")
        version = fields.get("Version", "")
        if not DIST_NAME.fullmatch(name):
            raise ValueError(f"invalid or missing distribution name: {name!r}")
        # Metadata must describe a single pin, never a comment or another line.
        line = f"{name}=={version}"
        if not PIN.fullmatch(line):
            raise ValueError(f"invalid or missing version for {name}: {version!r}")
        lines.append(line)

    # Apply the same version and duplicate checks as diff before printing any pins.
    # Exclusions are already canonical package names; absent names match nothing.
    pins = read_pins(Path("installed metadata"), data="\n".join(lines).encode("utf-8"))
    excluded = set(excluded)
    for name, version in sorted(pins.items()):
        if name not in excluded:
            print(f"{name}=={version}")


def _probe_one(parser, args, extra):
    snapshot, digest = _load_cli_snapshot(parser, args.snapshot, args.input_format)
    _validate_execution_args(parser, args)
    runner, selected = _prepare_runner(parser, args, extra, snapshot)
    trials = []
    for _ in range(args.repeats):
        started = monotonic()
        observation = runner(())
        outcome, reason = observation
        duration = monotonic() - started
        trials.append(Trial(
            (),
            outcome,
            reason,
            duration,
            getattr(observation, "phase", None),
            getattr(observation, "reason_code", None),
            dict(getattr(observation, "phase_seconds", {})),
        ))
    if args.repeats == 1:
        trial = trials[0]
        outcome = trial.outcome
        report = {
            "status": outcome.value,
            "reason": trial.reason,
            "phase": trial.phase,
            "reason_code": trial.reason_code,
            "probes": 1,
            "duration_seconds": trial.duration_seconds,
            "phase_seconds": trial.phase_seconds,
            "inputs": {"snapshot_sha256": digest, "snapshot": snapshot.metadata()},
        }
    else:
        aggregate = _repeated_candidate(trials, 0, args.repeats)
        outcome = Outcome(aggregate["outcome"])
        report = {
            "status": outcome.value,
            "reason": aggregate["reason"],
            "phase": None,
            "reason_code": None,
            "probes": aggregate["attempts"],
            "duration_seconds": aggregate["total_probe_seconds"],
            "phase_seconds": _phase_totals(trials),
            "repeats": args.repeats,
            "outcomes": aggregate["outcomes"],
            "trials": [
                {
                    "outcome": trial.outcome.value,
                    "reason": trial.reason,
                    "phase": trial.phase,
                    "reason_code": trial.reason_code,
                    "duration_seconds": trial.duration_seconds,
                    "phase_seconds": trial.phase_seconds,
                }
                for trial in trials
            ],
            "inputs": {"snapshot_sha256": digest, "snapshot": snapshot.metadata()},
        }
    if snapshot.format == "uv":
        report["reproducibility_note"] = _UV_PROJECTION_NOTE
    if args.json or args.save_report is not None:
        report["runtime"] = _runtime(args, selected)
        _emit_report(args, report)
    if not args.json:
        print(f"Status: {outcome.value} | probes: {report['probes']} | probe time: {report['duration_seconds']:.2f}s")
        print(f"Reason: {report['reason']}")
        if args.repeats > 1:
            print(
                f"Repeats: {args.repeats}; outcomes: "
                + ", ".join(f"{name}={report['outcomes'][name]}" for name in ("PASS", "FAIL", "UNKNOWN"))
            )
            for trial in trials:
                print(f"  {trial.outcome.value:7} {trial.reason} ({trial.duration_seconds:.2f}s)")
        if selected:
            print(f"Probe interpreter {selected['python_implementation']} {selected['python_version']}")
        if "reproducibility_note" in report:
            print(report["reproducibility_note"])
    return {Outcome.PASS: 0, Outcome.FAIL: 1, Outcome.UNKNOWN: 2}[outcome]


def _validate_one(parser, args, extra):
    """Parse one snapshot without executing anything or checking the running Python."""
    if extra:
        parser.error("unexpected test arguments")
    snapshot, digest = _load_cli_snapshot(parser, args.snapshot, args.input_format)
    roles = None
    if snapshot.direct_dependencies is not None:
        counts = Counter(map(snapshot.role, snapshot.pins))
        roles = {role: counts[role] for role in ("direct", "transitive")}
    if args.json:
        report = {
            "status": "VALID",
            "snapshot_sha256": digest,
            "snapshot": {**snapshot.metadata(), "roles": roles},
        }
        print(json.dumps(report, indent=2))
    else:
        print(f"Status: VALID | format: {snapshot.format} | packages: {len(snapshot.pins)}")
        if snapshot.root_project is not None:
            print(f"Root project: {snapshot.root_project} | requires-python: {snapshot.requires_python}")
        if roles is None:
            print(f"Roles: unknown ({snapshot.format} snapshots do not record them)")
        else:
            print("Roles: " + ", ".join(f"{role}={count}" for role, count in roles.items()))
    return 0


def _verify_report(parser, args, extra):
    if extra:
        parser.error("unexpected test arguments")
    result = verify_inputs(args.report, args.good, args.bad)
    matched = all(entry["match"] for entry in result.values())
    if args.json:
        print(json.dumps({"status": "MATCH" if matched else "MISMATCH", "inputs": result}, indent=2))
    else:
        for side, entry in result.items():
            print(f"{side}: {'MATCH' if entry['match'] else 'MISMATCH'}")
            if not entry["match"]:
                print(f"  recorded {entry['recorded_sha256']}")
                print(f"  actual   {entry['actual_sha256']}")
            if entry["matches_other_input"]:
                print(f"  This file matches the recorded {'bad' if side == 'good' else 'good'} hash.")
        if not matched:
            print("A mismatch means the bytes differ. It doesn't show whether the pins differ.")
    return 0 if matched else 1


def _verdict(field):
    return "match" if field["match"] else "differs"


def _outcome_totals(counts):
    return ", ".join(f"{outcome}={counts[outcome]}" for outcome in ("PASS", "FAIL", "UNKNOWN"))


def _change_text(changes):
    return ", ".join(
        f"{change['name']} {change['before'] or '(absent)'} -> {change['after'] or '(absent)'}"
        for change in changes
    ) or "(none)"


def _compare_text(report):
    fields = report["fields"]
    lines = [
        f"Status: {fields['status']['left']} -> {fields['status']['right']} "
        f"({_verdict(fields['status'])})",
        "Candidate changes: "
        f"{len(fields['candidate_changes']['left'])} -> "
        f"{len(fields['candidate_changes']['right'])} ({_verdict(fields['candidate_changes'])})",
    ]
    if not fields["candidate_changes"]["match"]:
        for side in ("left", "right"):
            lines.append(f"  {side}: {_change_text(fields['candidate_changes'][side])}")
    lines.append(f"Attempts: {fields['attempts']['left']} -> {fields['attempts']['right']} "
                 f"({_verdict(fields['attempts'])})")
    lines.append(f"Outcomes: {_outcome_totals(fields['outcomes']['left'])} -> "
                 f"{_outcome_totals(fields['outcomes']['right'])} ({_verdict(fields['outcomes'])})")
    inputs = fields["inputs"]
    if inputs["match"]:
        lines.append("Inputs: same recorded snapshot hashes")
    else:
        lines.append("Inputs: differs")
        for side in ("good", "bad"):
            if inputs["left"][side] != inputs["right"][side]:
                lines.append(f"  {side}_sha256: {inputs['left'][side]} -> {inputs['right'][side]}")
        if inputs["swapped"]:
            lines.append("  Both reports record the same snapshots in swapped good/bad order.")
    runtime = fields["runtime"]
    if runtime["match"]:
        lines.append("Runtime: same recorded metadata")
    else:
        lines.append("Runtime: differs")
        for key, values in runtime["differences"].items():
            lines.append(f"  {key}: {values[0]} -> {values[1]}")
    if "warning" in report:
        lines.append(f"Warning: {report['warning']}")
    if report["status"] == "MATCH":
        lines.append("The reports record the same status, candidate changes, attempts, inputs and runtime.")
    else:
        lines.append("The reports are not equivalent; see the fields marked differs.")
    return "\n".join(lines)


def _compare_reports(parser, args, extra):
    """Compare two saved bisect reports without parsing snapshots or running probes."""
    if extra:
        parser.error("unexpected test arguments")
    report = compare_reports(args.left, args.right)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(_compare_text(report))
    return 0 if report["status"] == "MATCH" else 1


def _check_wheelhouse(parser, args, extra):
    from .wheelhouse import inventory, verify_hashes

    if extra:
        parser.error("unexpected arguments after --")
    if not args.wheelhouse.is_dir():
        parser.error("--wheelhouse must be a directory", _PATH)
    good_format = args.good_format or args.input_format
    bad_format = args.bad_format or args.input_format
    if args.good == args.bad == "-":
        parser.error("only one snapshot may come from stdin")
    if ((args.good == "-" and good_format == "auto") or
            (args.bad == "-" and bad_format == "auto")):
        parser.error("stdin snapshots need an explicit flat or uv input format")
    good, _ = _load_cli_snapshot(parser, args.good, good_format)
    bad, _ = _load_cli_snapshot(parser, args.bad, bad_format)
    validate_pair(good, bad)
    report = inventory(good.pins, bad.pins, args.wheelhouse,
                       report_unused=args.report_unused, check_tags=args.check_tags)
    if args.verify_hashes:
        report["integrity"] = verify_hashes(report, good, bad, args.wheelhouse)
        if args.check_tags:
            report["note"] = "Checked filename tags for the running Python and locked SHA-256 digests."
        else:
            report["note"] = "Filename inventory with locked SHA-256 byte checks; see integrity for results."
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(report["note"])
        print(f"Required: {len(report['required'])}; missing: {len(report['missing'])}")
        for entry in report["missing"]:
            print(f"{entry['name']}=={entry['version']} ({', '.join(entry['snapshots'])})")
        for entry in report.get("incompatible", []):
            print(f"Incompatible: {entry['name']}=={entry['version']} ({', '.join(entry['snapshots'])})")
        if report["ignored_wheel_filenames"]:
            print(f"Ignored wheel filenames: {len(report['ignored_wheel_filenames'])}")
        if "unused_wheel_filenames" in report:
            print(f"Unused wheel filenames: {len(report['unused_wheel_filenames'])}")
            for filename in report["unused_wheel_filenames"]:
                print(f"  {filename}")
        if args.verify_hashes:
            integrity = report["integrity"]
            print(integrity["note"])
            for check in integrity["packages"]:
                print(f"{check['snapshot']}: {check['name']}=={check['version']}: {check['status']}")
                for artifact in check["artifacts"]:
                    print(f"  {artifact['status']}: {artifact['filename']!r}")
    if report["missing"] or report.get("incompatible"):
        return 1
    return 1 if args.verify_hashes and not report["integrity"]["verified"] else 0


def _check_output(parser, option, target):
    if target.exists() or target.is_symlink():
        parser.error(f"{option} must name a new file; existing files are not overwritten", _PATH)
    if not target.parent.is_dir():
        parser.error(f"{option} parent directory must exist", _PATH)


def _pin_bytes(pins):
    return "".join(f"{name}=={version}\n" for name, version in sorted(pins.items())).encode("utf-8")


def _write_pins(target, pins):
    data = _pin_bytes(pins)
    # Create exclusively even if a file appeared after the candidate preflight.
    with target.open("xb") as stream:
        stream.write(data)
    return hashlib.sha256(data).hexdigest()


def _normalize(parser, args, extra):
    """Rewrite one flat snapshot without executing anything."""
    if extra:
        parser.error("unexpected test arguments")
    if args.output is not None:
        _check_output(parser, "--output", args.output)
    snapshot, _ = _load_cli_snapshot(parser, args.snapshot, "flat")
    if args.output is not None:
        digest = _write_pins(args.output, snapshot.pins)
        print(f"Exported {len(snapshot.pins)} pins to {args.output}")
        print(f"Snapshot SHA-256: {digest}")
        return 0
    data = _pin_bytes(snapshot.pins)
    stream = getattr(sys.stdout, "buffer", None)
    if stream is None:
        sys.stdout.write(data.decode("utf-8"))
    else:
        # Bytes, because Windows text output would turn LF into CRLF.
        sys.stdout.flush()
        stream.write(data)
        stream.flush()
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        return _run(argv)
    except _InputError as exc:
        # Look at the raw arguments, because parsing them may be what failed.
        # Anything after "--" belongs to the test command.
        own_args = argv[:argv.index("--")] if "--" in argv else argv
        if not any(map(_is_json_errors, own_args)):
            argparse.ArgumentParser.error(exc.parser, str(exc))
        print(json.dumps({"error": {
            "category": exc.category,
            "message": str(exc),
            "exit_code": 2,
        }}, indent=2))
        raise SystemExit(2) from None


def _is_json_errors(arg):
    # argparse also accepts a shortened option, such as --json-err.
    return arg.startswith("--json-") and "--json-errors".startswith(arg)


def _report_options(parser, *, save=False):
    if save:
        parser.add_argument("--save-report", type=Path, metavar="FILE",
                            help="save the JSON run report to a new file without changing stdout")
    parser.add_argument("--report-version", type=int, choices=(REPORT_VERSION,),
                        help="wrap --json output and any --save-report file in the selected report format version")


def _emit_report(args, payload):
    if args.report_version is not None:
        payload = envelope(args.mode, payload, version=args.report_version)
    text = json.dumps(payload, indent=2)
    target = getattr(args, "save_report", None)
    if target is not None:
        # A different process may have created the file while the probes ran.
        try:
            with target.open("x", encoding="utf-8") as stream:
                print(text, file=stream)
        except OSError as exc:
            raise OSError(f"cannot write --save-report {target}: {exc}") from exc
    if args.json:
        print(text)


def _add_json_errors(parser):
    parser.add_argument("--json-errors", action="store_true",
                        help="report invalid input as a JSON object on stdout (still exits 2)")


def _run(argv):
    parser = _Parser(description="Isolate dependency regressions with reproducible tests.")
    parser.add_argument("--version", action="version", version=f"DepBisect {__version__}")
    sub = parser.add_subparsers(dest="mode", required=True)
    p = sub.add_parser("summarize", help="format a saved bisect report as Markdown")
    p.add_argument("report", type=Path, help="JSON file from bisect --json (plain or versioned)")
    _add_json_errors(p)
    p = sub.add_parser("verify-report", help="compare local snapshots with the hashes in a saved bisect report")
    p.add_argument("report", type=Path, help="JSON file from bisect --json (plain or versioned)")
    p.add_argument("good", type=Path, help="local file to compare with the recorded known-good hash")
    p.add_argument("bad", type=Path, help="local file to compare with the recorded known-bad hash")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("compare-reports",
                       help="compare status, candidates, attempts, inputs and runtime of two saved bisect reports")
    p.add_argument("left", type=Path, help="JSON file from bisect --json or --save-report (plain or versioned)")
    p.add_argument("right", type=Path, help="second report file of the same kind")
    p.add_argument("--json", action="store_true")
    for name in ("diff", "bisect"):
        p = sub.add_parser(name)
        p.add_argument("good", help="known-good flat pins or .lock (uv) snapshot; use - for stdin")
        p.add_argument("bad", help="known-bad flat pins or .lock (uv) snapshot; use - for stdin")
        if name == "diff":
            p.add_argument("--pep440", action="store_true",
                           help="compare versions using PEP 440 equivalence (requires packaging)")
        p.add_argument("--input-format", choices=INPUT_FORMATS, default="auto",
                       help="format of both input snapshots (default: auto; .lock means uv, otherwise flat)")
        p.add_argument("--json", action="store_true")
        _add_json_errors(p)
        _report_options(p, save=name == "bisect")
        if name == "diff":
            p.add_argument("--good-format", choices=INPUT_FORMATS,
                           help="override --input-format for the known-good snapshot")
            p.add_argument("--bad-format", choices=INPUT_FORMATS,
                           help="override --input-format for the known-bad snapshot")
            p.add_argument("--edges", action="store_true",
                           help="compare parent-child relationships between two uv locks")
            p.add_argument("--detailed", action="store_true",
                           help="show dependency roles on each side (unknown for flat pins)")
            p.add_argument("--fail-on-changes", action="store_true",
                           help="exit 1 if differences are found (0 identical, 2 invalid input)")
        if name == "bisect":
            p.add_argument("--project", type=Path, required=True)
            p.add_argument("--project-subdir", metavar="DIR",
                           help="run the test in this relative directory of the copied project")
            p.add_argument("--exclude-dir", action="append", default=[], metavar="DIR",
                           help="skip this project-relative directory when copying (repeatable)")
            p.add_argument("--temp-root", type=Path, metavar="DIR",
                           help="existing writable directory for disposable probe directories")
            p.add_argument("--python", type=Path, metavar="PATH",
                           help="trusted local Python executable for fresh probe environments")
            p.add_argument("--wheelhouse", type=Path)
            p.add_argument("--allow-index", action="store_true")
            p.add_argument("--execute", action="store_true", help="explicitly authorize trusted code execution")
            p.add_argument("--save-checkpoint", type=Path, metavar="FILE",
                           help="save confirmed candidates as the search runs, to a new file")
            p.add_argument("--resume", type=Path, metavar="FILE",
                           help="reuse confirmed candidates from a compatible local checkpoint")
            p.add_argument("--project-id", metavar="REV", help="immutable project revision for checkpoints")
            p.add_argument("--oracle-id", metavar="REV", help="identity of test code, artifacts and external inputs")
            p.add_argument("--write-candidate", type=Path, metavar="FILE",
                           help="export observed failing pins to a new flat snapshot (FOUND or PARTIAL)")
            p.add_argument("--include", action="append", type=_package_name, metavar="NAME",
                           help="only vary this package's change (repeat for multiple packages)")
            p.add_argument("--budget", type=int, default=64)
            p.add_argument("--time-budget", type=float, metavar="SECONDS",
                           help="total monotonic search time allowance; subprocess timeouts are capped by time remaining")
            search = p.add_mutually_exclusive_group()
            search.add_argument("--scan-masked", action="store_true",
                                help="test proper subsets when the selected update passes, within the same budgets")
            search.add_argument("--find-disjoint", action="store_true",
                                help="search residual changes for additional failing groups under the same budgets")
            p.add_argument("--repeats", type=int, default=1,
                           help="run each candidate N times; mixed/UNKNOWN results are UNKNOWN (default: 1)")
            p.add_argument("--progress", action="store_true", help="show live probe progress on stderr")
            p.add_argument("--timeout", type=float, default=120)
            _add_exit_options(p)
            p.add_argument("--test", nargs="+", required=True,
                           help="test executable and arguments; 0=pass, 1=fail, other=unknown; use -- before dash-prefixed test args")
    p = sub.add_parser("export-pins", help="convert a supported uv lock to flat pins without running probes")
    p.add_argument("snapshot", help="uv lock to read, regardless of filename; use - for stdin")
    p.add_argument("-o", "--output", type=Path, required=True, metavar="FILE", help="new flat snapshot file")
    _add_json_errors(p)
    p = sub.add_parser("normalize", help="write flat pins sorted by canonical name without running probes")
    p.add_argument("snapshot", help="flat snapshot to read, regardless of filename; use - for stdin")
    p.add_argument("-o", "--output", type=Path, metavar="FILE",
                   help="new flat snapshot file (default: write the pins to stdout)")
    _add_json_errors(p)
    p = sub.add_parser("explain", help="show why a uv lock includes a package")
    p.add_argument("snapshot", help="uv lock to inspect; use - for stdin")
    p.add_argument("package", help="dependency name")
    p.add_argument("--json", action="store_true", help="show dependency paths as JSON arrays")
    _add_json_errors(p)
    p = sub.add_parser("probe")
    p.add_argument("snapshot", help="flat pins or uv snapshot to probe; use - for stdin")
    p.add_argument("--input-format", choices=INPUT_FORMATS, default="auto",
                   help="snapshot format (default: auto; .lock means uv, otherwise flat)")
    p.add_argument("--json", action="store_true")
    _add_json_errors(p)
    _report_options(p, save=True)
    p.add_argument("--project", type=Path, required=True)
    p.add_argument("--project-subdir", metavar="DIR",
                   help="run the test in this relative directory of the copied project")
    p.add_argument("--exclude-dir", action="append", default=[], metavar="DIR",
                   help="skip this project-relative directory when copying (repeatable)")
    p.add_argument("--temp-root", type=Path, metavar="DIR",
                   help="existing writable directory for disposable probe directories")
    p.add_argument("--python", type=Path, metavar="PATH",
                   help="trusted local Python executable for fresh probe environments")
    p.add_argument("--wheelhouse", type=Path)
    p.add_argument("--allow-index", action="store_true")
    p.add_argument("--execute", action="store_true", help="explicitly authorize trusted code execution")
    p.add_argument("--repeats", type=int, default=1,
                   help="run the snapshot N times in fresh environments; mixed/UNKNOWN results are UNKNOWN (default: 1)")
    p.add_argument("--timeout", type=float, default=120)
    _add_exit_options(p)
    p.add_argument("--test", nargs="+", required=True,
                   help="test executable and arguments; 0=pass, 1=fail, other=unknown; use -- before dash-prefixed test args")
    p = sub.add_parser("check-wheelhouse", help="list required wheel filenames missing from a local wheelhouse")
    p.add_argument("good", help="known-good snapshot; use - for stdin")
    p.add_argument("bad", help="known-bad snapshot; use - for stdin")
    p.add_argument("--wheelhouse", type=Path, required=True)
    p.add_argument("--check-tags", action="store_true",
                   help="require a wheel with compatible filename tags for the running Python")
    p.add_argument("--input-format", choices=INPUT_FORMATS, default="auto")
    p.add_argument("--good-format", choices=INPUT_FORMATS)
    p.add_argument("--bad-format", choices=INPUT_FORMATS)
    p.add_argument("--verify-hashes", action="store_true",
                   help="verify local wheel bytes against SHA-256 in two supported uv locks")
    p.add_argument("--report-unused", "--report-unused-wheels", dest="report_unused",
                   action="store_true",
                   help="list valid wheel filenames not required by either snapshot without deleting them")
    p.add_argument("--json", action="store_true")
    _add_json_errors(p)
    p = sub.add_parser("validate", help="check one snapshot without executing anything")
    p.add_argument("snapshot", help="flat pins or uv snapshot to check; use - for stdin")
    p.add_argument("--input-format", choices=INPUT_FORMATS, default="auto",
                   help="snapshot format (default: auto; .lock means uv, otherwise flat)")
    p.add_argument("--json", action="store_true")
    _add_json_errors(p)
    extra = []
    if "--" in argv:
        split = argv.index("--")
        extra = argv[split+1:]
        argv = argv[:split]
    p = sub.add_parser("capture", help="write installed distributions as flat pins to stdout")
    p.add_argument("--exclude", action="append", default=[], type=_package_name, metavar="NAME",
                   help="omit this package from the captured pins (repeatable)")
    _add_json_errors(p)
    args = parser.parse_args(argv)
    if args.mode == "diff" and args.edges and (args.detailed or args.pep440):
        parser.error("--edges cannot be combined with --detailed or --pep440")
    # Without a JSON destination the version would have nothing to describe.
    if (getattr(args, "report_version", None) is not None and not args.json
            and getattr(args, "save_report", None) is None):
        parser.error("--report-version requires --json or --save-report")
    if args.mode == "capture":
        if extra:
            parser.error("unexpected arguments after --")
        try:
            _capture(args.exclude)
        except (OSError, ValueError) as exc:
            parser.error(str(exc), _PATH if isinstance(exc, OSError) else _SNAPSHOT)
        return 0
    try:
        if args.mode == "check-wheelhouse":
            return _check_wheelhouse(parser, args, extra)
        if args.mode == "validate":
            return _validate_one(parser, args, extra)
        if args.mode == "normalize":
            return _normalize(parser, args, extra)
        if args.mode == "verify-report":
            return _verify_report(parser, args, extra)
        if args.mode == "compare-reports":
            return _compare_reports(parser, args, extra)
        if args.mode == "export-pins":
            if extra:
                parser.error("unexpected test arguments")
            snapshot, _ = _load_cli_snapshot(parser, args.snapshot, "uv")
            digest = _write_pins(args.output, snapshot.pins)
            print(f"Exported {len(snapshot.pins)} pins to {args.output}")
            print(f"Snapshot SHA-256: {digest}")
            return 0
        if args.mode == "explain":
            if extra:
                parser.error("unexpected test arguments")
            snapshot, _ = _load_cli_snapshot(parser, args.snapshot, "uv")
            if args.json:
                print(json.dumps({
                    "target": canonical(args.package),
                    "root": snapshot.root_project,
                    "paths": list(snapshot.dependency_paths(args.package)),
                }, indent=2))
            else:
                for path in snapshot.dependency_paths(args.package):
                    print(" -> ".join(path))
            return 0
        if args.mode == "probe":
            return _probe_one(parser, args, extra)
        if args.mode == "summarize":
            if extra:
                parser.error("unexpected test arguments")
            try:
                print(summarize(args.report))
            except ValueError as exc:
                parser.error(str(exc), _PATH if isinstance(exc.__cause__, OSError) else _SNAPSHOT)
            return 0
        good_format = bad_format = args.input_format
        if args.mode == "diff":
            good_format = args.good_format or args.input_format
            bad_format = args.bad_format or args.input_format
        if args.good == args.bad == "-":
            parser.error("only one snapshot may come from stdin")
        # Reject ambiguous streams before waiting for EOF, whichever side is piped.
        if (args.good == "-" and good_format == "auto") or (args.bad == "-" and bad_format == "auto"):
            parser.error("stdin snapshots need an explicit flat or uv input format")
        good_snapshot, good_sha256 = _load_cli_snapshot(parser, args.good, good_format)
        bad_snapshot, bad_sha256 = _load_cli_snapshot(parser, args.bad, bad_format)
        if args.mode == "diff":
            validate_pair(good_snapshot, bad_snapshot)
        good, bad = good_snapshot.pins, bad_snapshot.pins
        if args.mode == "diff" and args.edges:
            changes = good_snapshot.edge_diff(bad_snapshot)
        elif args.mode == "diff" and args.detailed:
            changes = good_snapshot.detailed_diff(bad_snapshot)
        else:
            changes = diff(good, bad)
        if args.mode == "diff":
            if extra:
                parser.error("unexpected test arguments")
            if args.pep440:
                changes = _pep440_changes(good_snapshot, bad_snapshot, changes, args.detailed)
            if args.json:
                _emit_report(args, [asdict(c) for c in changes])
            else:
                print(f"Snapshots: {good_snapshot.format} ({len(good)} packages) -> {bad_snapshot.format} ({len(bad)} packages)")
                empty = "No dependency edge changes" if args.edges else "No dependency changes"
                print("\n".join(map(str, changes)) or empty)
            return 1 if args.fail_on_changes and changes else 0
        _validate_execution_args(parser, args)
        scope = None
        if args.include:
            included = set(args.include)
            missing = included.difference(c.name for c in changes)
            if missing:
                parser.error(f"--include has no change for {', '.join(sorted(missing))}")
            scope = {"included": sorted(included), "total_changes": len(changes)}
            changes = tuple(c for c in changes if c.name in included)
        if args.write_candidate is not None:
            _check_output(parser, "--write-candidate", args.write_candidate)
            if args.save_report is not None and args.save_report.resolve() == args.write_candidate.resolve():
                parser.error("--save-report and --write-candidate must name different files", _PATH)
        _validate_checkpoint(parser, args)
        runner, selected = _prepare_runner(parser, args, extra, good_snapshot, bad_snapshot)
        inputs = {
            "good_sha256": good_sha256,
            "bad_sha256": bad_sha256,
            "good_snapshot": good_snapshot.metadata(),
            "bad_snapshot": bad_snapshot.metadata(),
        }
        context = nullcontext()
        if args.resume is not None or args.save_checkpoint is not None:
            from .checkpoints import search_checkpoint
            context = search_checkpoint(args, runner, changes, _runtime(args, selected), inputs)
        with context as checkpoint:
            # The wall-clock search begins after input, interpreter and checkpoint preflight.
            deadline = SearchDeadline(args.time_budget) if args.time_budget is not None else None
            options = {"deadline": deadline} if deadline is not None else {}
            if checkpoint is not None:
                options["checkpoint"] = checkpoint
            if deadline is not None:
                runner.deadline = deadline
            probe = _with_progress(runner, args.budget, deadline) if args.progress else runner
            result = isolate(changes, probe, args.budget, repeats=args.repeats,
                             find_disjoint=args.find_disjoint, scan_masked=args.scan_masked, **options)
        time_exhausted = deadline is not None and deadline.remaining() <= 0
        report = asdict(result)
        if result.masked_scan is None:
            report.pop("masked_scan")
        if not args.find_disjoint:
            report.pop("disjoint_search", None)
        else:
            report["disjoint_search"]["note"] = (
                "Only disjoint residuals are searched; passing residuals do not exclude other failures."
            )
        if scope:
            report["scope"] = scope
        if args.json or args.save_report is not None:
            report["runtime"] = _runtime(args, selected)
        report["inputs"] = inputs
        if args.resume is not None:
            report["reused_candidates"] = [
                {"changes": [asdict(c) for c in key], "outcome": outcome, "attempts": args.repeats}
                for key, outcome in checkpoint.reused.items()
            ]
        counts = Counter(trial.outcome.value for trial in result.trials)
        report["summary"] = {
            "candidate_changes": len(changes),
            "budget": args.budget,
            "probes": len(result.trials),
            "total_probe_seconds": math.fsum(t.duration_seconds for t in result.trials),
            "total_phase_seconds": _phase_totals(result.trials),
            "outcomes": {outcome: counts[outcome] for outcome in ("PASS", "FAIL", "UNKNOWN")},
            "unknown_reasons": dict(Counter(
                trial.reason for trial in result.trials if trial.outcome.value == "UNKNOWN"
            )),
        }
        if deadline is not None:
            report["summary"]["time_budget_seconds"] = args.time_budget
            report["summary"]["search_elapsed_seconds"] = deadline.elapsed()
            report["summary"]["time_budget_exhausted"] = time_exhausted
        if args.repeats > 1:
            # Core records every execution, grouped contiguously by candidate.
            groups = []
            for start in range(0, len(result.trials), args.repeats):
                attempts = result.trials[start:start + args.repeats]
                groups.append(_repeated_candidate(attempts, start, args.repeats))
            report["repeated_candidates"] = groups
            report["summary"]["repeats"] = args.repeats
            report["summary"]["remaining_budget"] = args.budget - len(result.trials)
        report["next_step"] = _next_step(result, scoped=bool(scope), time_exhausted=time_exhausted)
        if args.repeats > 1 and result.status != "FOUND":
            report["next_step"] += " Inspect repeated candidate outcomes and allow sufficient budget for all repetitions."
        if good_snapshot.format == "uv":
            report["reproducibility_note"] = _UV_PROJECTION_NOTE
        if args.write_candidate is not None:
            # Only export a candidate that actually failed, never a boundary
            # failure or a candidate inferred from unknown test outcomes.
            observed_failure = (
                checkpoint is not None and checkpoint.reused.get(result.changes) == Outcome.FAIL
            ) or any(trial.changes == result.changes and trial.outcome == Outcome.FAIL
                     for trial in result.trials)
            if result.status in ("FOUND", "PARTIAL") and observed_failure:
                pins = apply(good, result.changes)
                digest = _write_pins(args.write_candidate, pins)
                report["candidate_export"] = {
                    "status": "WRITTEN",
                    "package_count": len(pins),
                    "one_minimal": result.one_minimal,
                    "format": "flat-pins",
                    "snapshot_sha256": digest,
                }
            else:
                report["candidate_export"] = {
                    "status": "NOT_WRITTEN",
                    "reason": "no observed failing candidate available",
                }
        if args.json or args.save_report is not None:
            _emit_report(args, report)
        if not args.json:
            print(f"Status: {result.status} | probes: {len(result.trials)} | verified 1-minimal: {result.one_minimal}"
                  f" | probe time: {report['summary']['total_probe_seconds']:.2f}s")
            phases = report["summary"]["total_phase_seconds"]
            if phases:
                print("Probe time by phase: " + ", ".join(
                    f"{phase}={seconds:.2f}s" for phase, seconds in phases.items()
                ))
            if selected:
                print(f"Probe interpreter {selected['python_implementation']} {selected['python_version']}")
            if deadline is not None:
                state = "exhausted" if time_exhausted else "not exhausted"
                print(f"Search time: {report['summary']['search_elapsed_seconds']:.2f}s / {args.time_budget:g}s ({state})")
            if args.resume is not None:
                print(f"Reused {len(checkpoint.reused)} confirmed candidates from checkpoint")
            if result.boundary_evidence:
                print(f"Boundary evidence: {result.boundary_evidence}")
            if result.masked_scan:
                scan = result.masked_scan
                print(f"Masked scan: selected update passed | subsets attempted: {scan.attempted}"
                      f" | UNKNOWN: {scan.unknown} | {scan.stop_reason}")
            print(
                "Outcomes: " + ", ".join(f"{outcome}={count}" for outcome, count in report["summary"]["outcomes"].items())
            )
            if scope:
                print(f"Search limited to {', '.join(scope['included'])} "
                      f"({len(changes)} of {scope['total_changes']} changes).")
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
            if result.disjoint_search is not None:
                for number, group in enumerate(result.disjoint_search.groups, 1):
                    print(f"Group {number}: verified 1-minimal: {group.one_minimal}")
                    for change in group.changes:
                        print(f"  {change}")
                    if group.unknown_removals:
                        print(f"  UNKNOWN removals: {', '.join(group.unknown_removals)}")
                    if group.budget_skipped_removals:
                        print(f"  Skipped removals: {', '.join(group.budget_skipped_removals)}")
                print(f"Disjoint search stop: {result.disjoint_search.stop_reason}")
                print(report["disjoint_search"]["note"])
            for trial in result.trials:
                print(f"  {trial.outcome.value:7} [{', '.join(c.name for c in trial.changes) or 'baseline'}] "
                      f"{trial.reason} ({trial.duration_seconds:.2f}s)")
            print(f"Next: {report['next_step']}")
            if "candidate_export" in report:
                export = report["candidate_export"]
                if export["status"] == "WRITTEN":
                    print(f"Candidate snapshot: {args.write_candidate} ({export['package_count']} pins; "
                          f"verified 1-minimal: {export['one_minimal']})")
                    print(f"Candidate snapshot SHA-256: {export['snapshot_sha256']}")
                else:
                    print(f"Candidate snapshot not written: {export['reason']}")
            if "reproducibility_note" in report:
                print(report["reproducibility_note"])
        return 0 if result.status == "FOUND" else 2
    except (OSError, ValueError) as exc:
        parser.error(str(exc), _PATH if isinstance(exc, OSError) else _SNAPSHOT)
if __name__ == "__main__":
    raise SystemExit(main())

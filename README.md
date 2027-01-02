# DepBisect

**Find which Python dependency updates actually broke your tests.**

[![Tests](https://github.com/DoneitP1/DepBisect/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/DoneitP1/DepBisect/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![PyPI](https://img.shields.io/pypi/v/depbisect-cli)](https://pypi.org/project/depbisect-cli/)

A grouped dependency update changes six packages. CI breaks, but testing each
upgrade alone still passes. The culprit may be an interaction between packages.

DepBisect is an open-source Python CLI for dependency regression debugging.
It compares pinned dependency snapshots, creates an isolated virtual
environment per candidate, runs your own test command, and uses delta debugging
to find a locally minimal failing combination.

### See it work

Actual output from the included offline demo:

```text
Status: FOUND | probes: 8 | verified 1-minimal: True
Outcomes: PASS=5, FAIL=3, UNKNOWN=0
  dbdemo-alpha: 1.0 -> 2.0
  dbdemo-beta: 1.0 -> 2.0
```

Six package upgrades went in; two interacting upgrades came out. The other four
were not required to reproduce this particular failure.

- **Test-driven:** works with pytest or any command using the documented exit codes.
- **Repeatable:** fresh venvs, a trusted offline wheelhouse and JSON probe reports.
- **Lockfile-aware:** exact `name==version` pins and a deliberately restricted
  native `uv.lock` subset.
- **Evidence, not blame:** installation conflicts and timeouts are UNKNOWN,
  never counted as passing or as a demonstrated regression.

## Install from PyPI

```bash
python -m pip install depbisect-cli
depbisect --version
```

[PyPI package](https://pypi.org/project/depbisect-cli/) · [GitHub releases](https://github.com/DoneitP1/DepBisect/releases)

## Quick start: run the demo

Requires Python 3.10+ with pip/venv (Python 3.11+ for uv lockfiles).
Clone once; the demo then builds tiny local wheels without downloading packages.

```bash
git clone https://github.com/DoneitP1/DepBisect.git
cd DepBisect
python demo/make_wheels.py
python -m depbisect diff demo/good.txt demo/bad.txt
python -m depbisect bisect demo/good.txt demo/bad.txt --project demo/project --wheelhouse demo/wheelhouse --execute --test python test_regression.py
```

For the installed CLI, run `python -m pip install .` from this repository,
then use `depbisect` instead of `python -m depbisect`. The distribution name
is `depbisect-cli`; the installed command and importable module remain
`depbisect`. See [release notes](CHANGELOG.md) for changes.

[See local test results](TEST_REPORT.md) · [See GitHub CI](https://github.com/DoneitP1/DepBisect/actions) · [Native uv.lock support](#native-uvlock-support-v02)

## When to use DepBisect

- A grouped Dependabot or Renovate update breaks a test suite, and several
  dependency versions changed together.
- Your application passes with an older lockfile and fails with a newer one.
- You need a small, reproducible candidate set before reporting an upstream bug.

Unlike `git bisect`, which usually searches project commits, DepBisect varies
the package versions while keeping a selected copy of your project fixed.
It is not a dependency resolver, vulnerability scanner or security sandbox.

## Save a run report

Add `--save-report run.json` to `probe` or `bisect` before `--test` to keep a
JSON artifact alongside the normal terminal output. The file contains the
same evidence as `--json`, including failed or inconclusive runs. Add
`--report-version 1` to save the versioned envelope instead of the plain payload,
with or without `--json`; combined with `--json` the file matches stdout.
Progress stays on stderr and the run keeps its exit status.

Choose a new file in an existing directory, separate from `--write-candidate`.
DepBisect checks the destination before probing and creates the file exclusively
when the result is ready. A path or write error exits with status 2.
Invalid input does not produce a run report.

## Versioned JSON reports

Existing `diff --json`, `probe --json` and `bisect --json` output remains unchanged.
To opt in to a stable machine-readable contract, add `--report-version 1`:

```bash
python -m depbisect diff good.txt bad.txt --json --report-version 1
```

Every version 1 result has the envelope `{"schema_version": 1, "mode": "diff",
"report": [...]}`. The `mode` is `diff`, `probe`, or `bisect`, and `report`
contains the corresponding legacy JSON payload (a list for diff, an object
for probe and bisect). The version is an integer independent of the package
version. `--report-version` needs a JSON destination: `--json` for stdout, or
`--save-report FILE` on `probe` and `bisect` to keep the terminal readable.
Requesting an unsupported version, or neither destination, is an input
error. Invalid-input output requested via `--json-errors` retains its separate,
existing error shape; it is not a result report. Forwarded test arguments after
`--` are not interpreted as DepBisect options. Exit statuses are unchanged.
`summarize` accepts both plain and version 1 bisect reports.

Compatibility policy: within a schema version, existing documented fields,
types and meanings will not be removed, renamed or changed incompatibly.
Optional additive fields may appear; consumers should ignore fields they do
not recognize and check `schema_version` and `mode` before reading the payload.
A breaking change requires a new schema version; unsupported versions are
rejected instead of silently interpreted. Human-readable reasons, timing
values and interpreter metadata are observations, not stable identifiers.
Fixtures under `tests/fixtures/reports/` show representative version 1 results.

## Capture installed versions

Run this with the Python interpreter for each environment, using a different
output file each time. DepBisect must be available to that interpreter.

```bash
python -m depbisect capture > good.txt
```

This reads installed distribution metadata without importing the packages.
It writes sorted, normalized names and preserves the recorded version spelling.
Duplicate normalized names or invalid flat pins stop capture before any pins
are printed. Check the exit status before using the file. Inspect the result
for tooling such as pip and DepBisect itself. To leave named bootstrap
packages out of the pins, repeat `--exclude NAME`, for example
`python -m depbisect capture --exclude pip --exclude setuptools > good.txt`.
Names are matched after the same normalization as captured pins, so spelling
and case differences do not matter, and excluding a package that is not
installed changes nothing. Without `--exclude`, every captured distribution
is listed, including pip, setuptools and wheel. Flat pins do not record the
interpreter, platform, package sources, editable paths, hashes or build options.

## Real project

Supply two complete, platform-specific snapshots in exact `name==version`
format. Comments are supported; ranges, URL installs, markers, extras,
recursive includes and hashes are rejected in flat snapshots. Each version must
be a complete [PEP 440](https://peps.python.org/pep-0440/) version: epochs,
pre-, post- and development releases and local versions are accepted, while a
malformed one such as `1!!2` is an error that names the file and line. Export pinned
dependencies for the same Python version and OS from your two environments
(or use the native uv.lock subset below). A snapshot is the
full dependency closure, excluding the separately provided test tooling
bootstrap; incomplete pins may produce UNKNOWN.

```bash
python -m depbisect diff good.txt bad.txt
python -m depbisect bisect good.txt bad.txt --project ./my-test-project --wheelhouse ./trusted-wheels --execute --test python -- -m pytest -q
```

By default, `bisect` and `probe` run tests at the root of each fresh project
copy. For a monorepo, add `--project-subdir packages/api` before `--test` to
run the test command in that package. It can still read shared fixtures and
project-level configuration. Installation and dependency checks stay at the
copied root. The path must be relative and resolve to a directory inside
the copy. Missing and excluded directories are rejected.

To avoid copying large generated data on every probe, use repeatable
`--exclude-dir DIR` with `bisect` or `probe`, for example `--exclude-dir data/cache`.
Each path must name an existing directory relative to `--project` (not the
project root, an absolute path, a path containing `..`, or a symlink/junction
at any path component). Only the selected subtree is skipped: a directory
with the same name elsewhere is still copied. The original project is not
modified. An exclusion cannot contain the selected `--project-subdir`.
Omitting the option preserves the default copy rules.

By default, the Python running DepBisect creates each fresh virtual
environment. To test another installed version, pass a trusted executable
path such as `--python /opt/python3.12/bin/python` before `--test` on
`probe` or `bisect`. Use `--test python` to run the environment's Python.
DepBisect checks the executable after `--execute` and reports the selected
runtime in `--json`. It never downloads Python or searches `PATH` for it.
The interpreter needs the `venv` and `ensurepip` modules. If either is missing,
DepBisect stops before the first probe. Debian and Ubuntu ship `ensurepip` in
the separate `python3-venv` package.

For both `bisect` and `probe`, pip reads `--wheelhouse` from its original path.
If that directory is inside `--project`, each temporary project copy skips
just that subtree. Other directories with the same name are copied as usual.
An external wheelhouse or one equal to the project root leaves the normal
copy rules unchanged. Use a separate subdirectory to avoid copying wheels
stored at the project root.

Include pytest itself in your snapshots if needed. The tested command receives
exit code semantics: **0 pass, 1 regression, anything else unknown**. Adapt
test commands to that convention. Avoid commands that return 1 for setup
errors unrelated to the regression.

Probes are unattended: pip and the test command get an empty standard input,
even if you run DepBisect in a terminal or pipe a snapshot into it. A command
that waits for an answer reads end-of-file at once instead of blocking until
`--timeout`. An unhandled `EOFError` in a Python test exits with 1 and so counts
as a regression. If your test needs input, supply it inside the project, for
example from a file.

A test wrapper with a different exit convention can use `--pass-codes 0,5`
and `--fail-codes 2` with either `probe` or `bisect`. Each comma-separated
set replaces its own default; codes must be integers from 0 to 255 and the
sets must not overlap. Unmapped exits and signals are UNKNOWN. Install,
dependency checking, environment setup and timeouts are always handled
independently of this mapping. JSON records an explicitly supplied mapping
in `runtime.pass_codes` and `runtime.fail_codes`. DepBisect's own exit codes
are unchanged.

### Turning oracle exit codes into reliable outcomes

Use the table below when adapting a test command or wrapper so assertion
failures are separated from infrastructure or collection errors:

| Condition | Outcome | `phase` | `reason_code` |
| --- | --- | --- | --- |
| Test command exits with a code in `--pass-codes` (default `0`) | `PASS` | `test` | `test_passed` |
| Test command exits with a code in `--fail-codes` (default `1`) | `FAIL` | `test` | `test_failed` |
| Test command exits with an unmapped code (for example, pytest exit `5` for no tests collected, `2` for interrupted/usage error, or `3` for internal error under default settings) | `UNKNOWN` | `test` | `unexpected_exit` |
| Test command is terminated by a signal (negative return code on POSIX) | `UNKNOWN` | `test` | `unexpected_exit` |
| Test executable is missing | `UNKNOWN` | `test` | `test_command_not_found` |
| Virtualenv setup, `pip install`, or `pip check` returns nonzero | `UNKNOWN` | `setup` / `install` / `dependency_check` | `subprocess_error` / `install_failed` / `inconsistent_dependencies` |
| Any phase exceeds `--timeout` or `--time-budget` | `UNKNOWN` | current phase | `timeout` / `time_budget_exhausted` |

`UNKNOWN` means the probe did not produce a valid test verdict. It is **not**
evidence that a candidate caused the regression, so avoid mapping setup errors,
missing fixtures, or interruptions into `--fail-codes`. For example, with
`pytest`, exit code `5` means no tests were collected; leave it unmapped unless
you have explicitly confirmed that zero collected tests should count as a pass
for your wrapper.

#### Worked toy example (custom exit policy)

With synthetic files (`empty.txt`, an empty `wheels/` directory, and a tiny
`proj/oracle.py` that exits with its first argument):

```python
# proj/oracle.py
import sys
sys.exit(int(sys.argv[1]))
```

Running `depbisect probe` with `--pass-codes 0,5 --fail-codes 2`:

```bash
depbisect probe empty.txt --project proj --wheelhouse wheels --execute \
  --pass-codes 0,5 --fail-codes 2 --json --test python oracle.py 5
```

Verified outcomes on Python `3.12.16` (DepBisect `0.6.0`, offline empty
snapshot):

| Oracle exit | Probe exit | JSON `status` | JSON `reason` | JSON `reason_code` |
| --- | --- | --- | --- | --- |
| `0` | `0` | `PASS` | `test exit 0` | `test_passed` |
| `5` | `0` | `PASS` | `test exit 5` | `test_passed` |
| `2` | `1` | `FAIL` | `test exit 2` | `test_failed` |
| `3` | `2` | `UNKNOWN` | `test exit 3 (expected one of 0, 2, 5)` | `unexpected_exit` |

In each JSON output, `runtime.pass_codes` is `[0, 5]` and
`runtime.fail_codes` is `[2]`.

Before an offline search, check whether the two snapshots' required wheel
filenames are present locally. This static command uses the same optional
`packaging` dependency as `diff --pep440` (`pip install depbisect-cli[pep440]`):

```bash
depbisect check-wheelhouse good.txt bad.txt --wheelhouse ./wheels --json
```

Names and versions are matched using package-name normalization and PEP 440
version equivalence. Flat pins and supported uv locks are accepted, with the
usual format overrides, including one explicit-format stdin snapshot (`-`). The command lists missing pairs and invalid wheel
filenames, never opens wheel archives, installs anything or contacts an
index. Filename presence is not a guarantee of interpreter/platform
compatibility, artifact integrity, or a successful install. Exit 0 means
all required names/versions have matching filenames, 1 means missing
pairs, and 2 means invalid input.

Add `--check-tags` to require at least one wheel per pin whose interpreter,
ABI and platform tags match the Python running DepBisect. To check a specific
trusted environment, run its `python -m depbisect check-wheelhouse good.txt
bad.txt --wheelhouse ./wheels --check-tags`. A compressed tag such as
`py2.py3-none-any` matches if any of its alternatives is supported.

With this option, exit 1 also covers pins with only incompatible wheels.
JSON keeps all matching filenames in `wheels`, adds `compatible_wheels` per
pin and lists `incompatible` pins separately from `missing` pins. Tag checks
do not inspect wheel contents or verify that installation will succeed.

Add `--report-unused` to list valid wheel filenames that neither snapshot
requires, such as stale artifacts left in the local wheelhouse:

```bash
depbisect check-wheelhouse good.txt bad.txt --wheelhouse ./wheels --report-unused --json
```

The opt-in `unused_wheel_filenames` field is sorted and kept separate from
`ignored_wheel_filenames`, which holds invalid wheel names and non-regular
entries. Unused wheels are only reported: they are never modified, moved or
deleted, and they do not change the exit code. The default JSON schema is
unchanged when the option is omitted.

When both snapshots are supported uv locks, optionally compare local wheel
bytes against their recorded SHA-256 digests:

```bash
depbisect check-wheelhouse good.uv.lock bad.uv.lock --wheelhouse ./wheels --verify-hashes --json
```

The opt-in check streams bytes only from matching local wheel filenames. It
checks exact locked artifact names for each snapshot independently; unrelated
files and equivalent-version filenames not recorded in that lock are not
verified. As with filename inventory, regular-file symlinks in the explicitly
selected trusted wheelhouse are followed. Each required package must have at least one matching locked
alternative. An absent alternative is reported but is not a failure if another
locked alternative matches; a local locked filename with altered bytes is
a failure even if another alternative matches. The `integrity` JSON field
contains per-snapshot package and artifact statuses (`MATCH`, `MISSING`,
`MISMATCH`), expected digests, and actual digests for checked files. The exit
code is 1 for missing required artifacts or mismatched bytes, 2 for input/read
errors, and 0 when every package passes. With both `--check-tags` and
`--verify-hashes`, either check can cause exit 1. With none of these options,
the default filename-only behavior and JSON schema are unchanged. This is a static
comparison to the supplied locks, not proof of wheel compatibility, lock
authenticity, or successful installation. No wheels are downloaded, extracted,
installed or executed.

You can opt into network-backed package installation with `--allow-index`;
default installation is offline and only prebuilt wheels are accepted.
`--json` emits trials, result, source snapshot SHA-256 hashes, package counts,
PASS/FAIL/UNKNOWN totals, grouped unknown reasons and an actionable next step. Set
`--budget` for maximum actual probe executions (default 64) and `--timeout` per
subprocess (default 120 seconds).

Each trial records the elapsed time for one fresh probe, including environment
setup, installation, dependency checks and the test command. In `--json`,
`trials[].duration_seconds` and `summary.total_probe_seconds` are numeric seconds.
The total includes individual PASS, FAIL and UNKNOWN probes (not candidate-group outcomes). Cache hits and candidates
skipped for lack of budget add no trials or time.

`trials[].phase_seconds` (and `phase_seconds` in `probe --json`) splits that time
into `setup` (project copy and fresh venv), `install`, `dependency_check` and
`test`. A phase that times out or fails is included with the time it took.
Phases that were not reached are left out, and so is `install` when a snapshot
has no pins.

`bisect` prints the totals by phase and includes them in
`summary.total_phase_seconds` in JSON. Each executed repeat counts once.
A measured zero is included, while a phase no probe reached is absent.
The phase totals exclude cleanup and other probe overhead, so their sum can
be less than `summary.total_probe_seconds`.

### Normalize flat pins

Two flat snapshots with the same pins can still differ in order, comments,
name spelling or line endings. `normalize` writes them in one form:

```bash
python -m depbisect normalize requirements.txt
python -m depbisect normalize requirements.txt --output pins.txt
```

The output has one pin per line, sorted by canonical package name, in UTF-8
with LF line endings and without comments. Versions stay as they are written
in the input, so `1.0` does not become `1.0.0`. The same pins always give the
same bytes, and normalizing the output again changes nothing.

Without `--output` the pins go to stdout. With it they go to a new file in an
existing directory, and the printed SHA-256 covers its exact bytes. Malformed
pins, duplicate packages and existing destinations produce exit code 2 and no
output. The command works offline and runs no probes. For a uv lock, use
[`export-pins`](#native-uvlock-support-v02) instead.

### Check one snapshot first

Use `validate` to check that a snapshot is supported before you start a bisect.
It only parses the file: it runs no project code, creates no environment and
doesn't use the network.

```bash
python -m depbisect validate good.txt
python -m depbisect validate uv.lock --json
```

It reports the format and the number of pins. For a uv lock it also reports the
root project, the supported Python range and how many packages are direct or
transitive. A flat snapshot doesn't record these, so they are `null` in `--json`.
The exit code is **0 for a valid snapshot and 2 for an invalid one or a usage
error**. Select the parser with `--input-format flat` or `--input-format uv` if
the file name doesn't match its content. The Python that runs `validate` doesn't
have to satisfy the range in the lock; `bisect` and `probe` check that later.

### Limit the search to selected changes

Repeat `--include NAME` to vary only those changes against the good snapshot.
For example, the demo failure requires both of these upgrades together.

```bash
python -m depbisect bisect demo/good.txt demo/bad.txt --include dbdemo-alpha --include dbdemo-beta --project demo/project --wheelhouse demo/wheelhouse --execute --test python test_regression.py
```

Choose packages that changed. DepBisect lowercases names and replaces each
run of `-`, `_` or `.` with a single hyphen. Duplicate names count once. Other
packages keep their baseline versions or stay absent, including in exported
candidates. A passing subset leaves the outcome of the full update unknown.

The text report lists the selection. With `--json`, `scope.included` lists
the normalized names and `scope.total_changes` counts all changes between the
inputs. `summary.candidate_changes` counts only the selected changes. Omit
`--include` to search all changes.

### Check repeated trials for flaky tests

Use `bisect --repeats N` (default 1) to run each unique candidate in N
fresh environments, including the baseline and the initial set of changes.
Only unanimous PASS or unanimous FAIL establishes that candidate outcome.
Mixed results and any UNKNOWN observation produce aggregate UNKNOWN.
`--budget` counts actual executions, not groups: if fewer than N executions
remain, the entire new group is skipped (UNKNOWN), and no partial group
can certify a result. Cached groups cost no additional executions.
For example, `--repeats 3 --budget 60` permits at most 20 unique candidates.
Add `--time-budget SECONDS` to `bisect` to bound the whole search with a
finite, positive monotonic wall-clock allowance. The clock starts after input
validation and any selected-interpreter preflight. It includes the baseline,
repeated probes, environment preparation, installation and test execution.
Each subprocess timeout is capped at the remaining allowance (venv creation is
also bounded); no further phase or probe starts once the allowance has expired.
A filesystem operation, process launch or cleanup already underway may finish
after the deadline, so the limit is not a hard real-time process kill.
An interrupted attempt is UNKNOWN; any incomplete repeat group is UNKNOWN,
even if every recorded attempt passed or failed. The probe-count budget still
reserves complete repeat groups. Cached observations remain available, while
untested removals cannot establish minimality. JSON includes
`summary.time_budget_seconds`, `summary.search_elapsed_seconds` and
`summary.time_budget_exhausted` only when this option is enabled.
For example, `--time-budget 30 --budget 64 --repeats 2` allows
up to 64 attempts, stopping new work at 30 seconds.

Use `--progress` to see each actual attempt. With `--repeats` greater than 1,
`--json` keeps the individual `trials` and adds `summary.repeats`,
`summary.remaining_budget` and `repeated_candidates`. Each recorded group
includes its aggregate `outcome`, zero-based `trial_indices`, number of
`attempts`, PASS/FAIL/UNKNOWN counts in `outcomes`, and the sum of its
trial durations in `total_probe_seconds`. The `reason` field explains the
aggregate outcome.

- `UNANIMOUS` for all PASS or all FAIL.
- `MIXED_OUTCOMES` for both PASS and FAIL with no UNKNOWN.
- `UNKNOWN_ATTEMPT` if any attempt returned UNKNOWN, even alongside PASS and FAIL.

Groups skipped for lack of budget have no entry in `repeated_candidates`.

This is a consistency check, not statistical proof that a test is stable.
The single-snapshot `probe` command also accepts opt-in `--repeats N` (default 1)
for stability checks without searching or claiming minimality.

### Find failures hidden by a passing update

Suppose upgrading A and B together breaks the test, but upgrading C as
well fixes it. The baseline and the full update both pass. By default
DepBisect stops there with `REGRESSION_NOT_REPRODUCED`. To explore
intermediate upgrades, opt in with:

```bash
python -m depbisect bisect good.txt bad.txt --project ./my-test-project --wheelhouse ./trusted-wheels --execute --scan-masked --budget 32 --json --test python test_regression.py
```

Only a passing baseline and a **passing** selected update trigger the
scan. A failing update follows the usual reduction path. An UNKNOWN
update does not establish a pass. With `--include`, only the selected
changes participate. Use `--find-disjoint` separately.

The scan tries nonempty proper subsets in increasing size, in change
order within each size. It stops at the first reproducible failure and
reuses earlier observations to check each single removal. In the example
it probes the baseline, ABC, A, B, C, then AB. If A and B individually
pass, AB is `FOUND`. If either was UNKNOWN, AB is `PARTIAL`.
`--write-candidate` exports the failing subset with C at its old version.

There can be exponentially many subsets. All probes share the original
`--budget`, `--time-budget` and `--repeats` rules, including the two
boundary checks. When scanning, `boundary_evidence` describes the passing
selected update. JSON adds `masked_scan` with counts of proper subsets
`attempted` and `unknown` (including interrupted repetitions), and a
`stop_reason` of `FAILURE_FOUND`, `BUDGET_EXHAUSTED`,
`TIME_BUDGET_EXHAUSTED` or `ALL_SUBSETS_TESTED`. Without a failure the
status stays `REGRESSION_NOT_REPRODUCED` (exit 2). Only
`ALL_SUBSETS_TESTED` with zero UNKNOWNs and no failure means every
combination in scope passed this test.

### Additional disjoint failure groups

Pass `--find-disjoint` to bisect to search for additional independent
regressions after verifying the first locally 1-minimal failing group:

```bash
python -m depbisect bisect good.txt bad.txt --project ./my-test-project --wheelhouse ./trusted-wheels --execute --find-disjoint --budget 64 --json --test python test_regression.py
```

Each group is tested against the original known-good snapshot, not against
previously found groups. The verified group's changes are removed from the
remaining search; the residual must itself fail before it is reduced. All
groups share the same total probe and optional wall-clock time budgets, as well
as cached candidate outcomes,
including `--repeats`. A failing but unverified group is reported as such
and stops the search. A passing residual, UNKNOWN outcome, exhausted budget
or empty residual also stops it. If the shared time budget expires, the
stop reason is `TIME_BUDGET_EXHAUSTED`; previously verified groups retain
their evidence, but incomplete groups cannot become 1-minimal. In particular, a passing residual does not
prove that every subset of it passes. Overlapping groups and hidden failures
are not exhaustively searched.

The optional JSON `disjoint_search` section lists groups (including the
first), their `one_minimal` flags and unknown/skipped removals, remaining
changes (excluding verified groups), and the stop reason. The existing
top-level status, candidate, exit code and optional `--write-candidate`
export still refer to the first group. The overall trial list and summary
include the residual search.

Add `--progress` to `bisect` to see each probe start and finish on stderr.
Each line shows the probe number, budget and candidate size. The completion
line includes the outcome and reason. Cache hits stay silent, and `--json`
still writes a single report to stdout.

## Export a failing candidate (v0.3)

Save the exact candidate package pins for reproducing the failure outside the
search, instead of manually combining the reported changes with the baseline:

```bash
python -m depbisect bisect demo/good.txt demo/bad.txt --project demo/project --wheelhouse demo/wheelhouse --execute --write-candidate failing.txt --test python test_regression.py
python -m depbisect diff demo/good.txt failing.txt
```

The output is a sorted, complete flat name/version snapshot of the observed
failing candidate, including additions and removals. FOUND means it is verified
1-minimal under the test oracle; PARTIAL means it failed but minimality remains
unverified (the command still exits 2). If the boundary conditions fail, no
file is created. Existing files are never overwritten; choose a new path in
an existing directory. When used with `--json`, the report adds a
`candidate_export` object describing whether the export was written and its
minimality status. Successful exports also include `candidate_export.snapshot_sha256`
(and display the SHA-256 in the text output). This hashes the exact UTF-8 bytes
written, with LF line endings, including empty snapshots. It matches
`inputs.snapshot_sha256` when the unchanged file is replayed using `probe --json`.
No hash is reported for an export that did not write a file.
An exported uv candidate is a flat pin projection, not a
hash-verified uv.lock. Reproduce it using the same trusted wheelhouse and test
environment.

### Replay one exact snapshot

Use `probe` to recheck an exported candidate without running the reduction
search again. It creates a single fresh environment using the same runner
and package/dependency validation as `bisect`.

```bash
python -m depbisect probe failing.txt --project demo/project --wheelhouse demo/wheelhouse --execute --test python test_regression.py
```

With `--json`, the report includes the single outcome, reason, elapsed
seconds, original snapshot SHA-256 and runtime context. The exit code
is **0 for PASS, 1 for FAIL, or 2 for UNKNOWN or usage error**. A FAIL is one
observed test failure, not evidence of 1-minimality or causation. Use
`bisect` to isolate changes and verify minimality. The same supported flat and
uv snapshot limits apply. For a flat snapshot named `.lock` or uv content
with another suffix, select the parser using `--input-format flat` or
`--input-format uv`, respectively. Installation is offline unless `--allow-index`
is explicitly provided; the `--execute` opt-in remains required.

To check stability on a single snapshot, add opt-in `--repeats N` (default `1`).
Each attempt runs in a separate fresh environment and all `N` attempts execute
using the same `UNANIMOUS`, `MIXED_OUTCOMES` and `UNKNOWN_ATTEMPT` aggregation
rules as `bisect`. With `--repeats` greater than 1, `--json` adds `repeats`,
`outcomes` (PASS/FAIL/UNKNOWN counts) and `trials` (each individual attempt),
sets `probes` to the actual attempt count, sets `duration_seconds` to the sum
of attempt durations, sets `phase_seconds` to the summed reached phase times,
and sets top-level `phase` and `reason_code` to `null`. The exit code remains
**0 for unanimous PASS, 1 for unanimous FAIL, or 2 for UNKNOWN (including mixed
outcomes or any UNKNOWN attempt) or usage error**. Repeated single-snapshot
probes are a stability check only and make no 1-minimality or causation claim,
even when all attempts fail; use `bisect` to isolate changes and verify
minimality.

### Errors as JSON

Add `--json-errors` to these subcommands (`diff`, `probe`, `bisect`, `check-wheelhouse`,
`validate`, `capture`, `export-pins`, `normalize`, `explain` or `summarize`) when a script reads the
output. Invalid input is then reported as one JSON object on stdout instead of
the usage text on stderr:

```json
{
  "error": {
    "category": "path",
    "message": "--wheelhouse must be a directory",
    "exit_code": 2
  }
}
```

`category` is one of these fixed values. The wording of `message` may change.

- `usage`: an option is missing, unknown, invalid or conflicts with another one.
- `path`: a file or directory is missing, can't be read or written, or can't be
  used for that option.
- `snapshot`: a snapshot was read but not accepted, for example because of a
  malformed pin or an unsupported uv lock.

The exit code is 2 with or without the flag. An UNKNOWN probe and an unfinished
bisect also exit 2, but they print a normal report without `error`. The flag
does not change successful output, so combine it with `--json` as needed.

### Probe reason codes

For automation, read `phase` and `reason_code` at the top level of
`probe --json` or on each `trials[]` entry in `bisect --json`. The phase
identifies where that attempt ended. For example, an install timeout gives
`"phase": "install"` and `"reason_code": "timeout"` with outcome `UNKNOWN`.
The human-readable `reason` describes each result. A missing test executable
returns `UNKNOWN` with `test_command_not_found`; the message never includes
the executable path or raw exception details.

| Phase | Reason codes |
| --- | --- |
| `setup` | Project copy or environment creation errors use the shared codes below. |
| `install` | `install_failed` |
| `dependency_check` | `inconsistent_dependencies` |
| `test` | `test_passed`, `test_failed`, `unexpected_exit`, `test_command_not_found` |

Any phase can also report `timeout`, `os_error` or `subprocess_error` without
including the command, its output or exception details. Custom Python probes
returning plain `(outcome, reason)` pairs leave both fields unset (`null`).

## Native uv.lock support (v0.2)

For a supported uv lock, name it `uv.lock` or another filename ending in `.lock`.
No conversion is needed.

```bash
python -m depbisect diff tests/fixtures/good.uv.lock tests/fixtures/bad.uv.lock
python -m depbisect bisect old.uv.lock new.uv.lock --project ./my-test-project --wheelhouse ./trusted-wheels --execute --test python -- -m pytest -q
```

To save just the pins from one supported uv lock, use Python 3.11 or newer.
The command reads uv TOML regardless of the input filename.

```bash
python -m depbisect export-pins tests/fixtures/good.uv.lock --output pins.txt
```

This writes `certifi==2025.8.3` and `idna==3.10` on separate lines. The
virtual project is omitted. The output uses sorted, normalized package names,
UTF-8 and LF line endings. The printed SHA-256 covers those exact bytes.
Choose a new file in an existing directory. Invalid locks and existing
destinations produce exit code 2. Export works offline and runs no probes.

Both `diff` and `bisect` accept `--input-format {auto,flat,uv}`. The default
`auto` detects each snapshot by filename: `.lock` is uv (case-insensitive), and
other suffixes are flat pins. When both input files use a different naming
convention, choose the parser explicitly without renaming the files:

```bash
# Exact name==version pins with a .lock suffix.
python -m depbisect diff good-requirements.lock bad-requirements.lock --input-format flat
# uv lock contents saved with a .txt suffix.
python -m depbisect diff good-uv.txt bad-uv.txt --input-format uv
```

For `diff`, use `--good-format` and `--bad-format` to override `--input-format`
on either side. For example, compare flat pins with a uv lock when both
filenames end in `.lock`.

```bash
python -m depbisect diff requirements.lock uv.lock --good-format flat --bad-format uv
```

Each override accepts `auto`, `flat`, or `uv`. An omitted option inherits
`--input-format`. An explicit `auto` restores filename detection for that side.
A parse error stops the comparison without trying another format. `bisect`
still requires two snapshots of the same format.

By default, `diff` compares the exact version strings. To treat equivalent
PEP 440 versions such as `1.0` and `1.0.0` as equal, install the optional
extra with `python -m pip install 'depbisect-cli[pep440]'` and run
`python -m depbisect diff good.txt bad.txt --pep440`. This validates every
pin in both snapshots. Unsupported versions stop the comparison with exit 2.
Distinct local labels and prereleases still count as changes, and the output
preserves the original spelling. Role changes remain visible with `--detailed`.
This option applies only to `diff`.

To compare a snapshot produced by a pipeline, use `-` in place of one snapshot
path. Because stdin has no filename, select its format explicitly with
`--input-format flat` or `--input-format uv` (or the side-specific option for
`diff`). `validate` and `probe` also require an explicit format for stdin;
`explain` and `export-pins` already use uv. Reports that record a SHA-256 digest
cover the exact bytes consumed, not re-encoded text. Use `./-` if the input
really is a file named `-`.

```bash
python -m depbisect capture | python -m depbisect validate - --input-format flat --json
cat good.txt | python -m depbisect diff - bad.txt --input-format flat
```

Use `diff --detailed` to see which changes affect the project's own dependencies.

```bash
python -m depbisect diff old.uv.lock new.uv.lock --detailed --json
```

A dependency listed by the virtual root is `direct`, even if another package
also depends on it. Other reachable packages are `transitive`. A missing pin
is `absent`. With two uv locks, the detailed diff also shows changes of role
at the same version, for example `helper: 2 -> 2 [transitive -> direct]`.
Flat pins have an `unknown` role, so a comparison involving a flat file only
reports pin changes. Detailed JSON adds `before_role` and `after_role` to
each change. Without `--detailed`, the output stays the same.

Use `diff --edges` to see when a different package starts pulling in a
dependency, even if every version and direct or transitive role stays the same.

```bash
python -m depbisect diff old.uv.lock new.uv.lock --edges --json --fail-on-changes
```

For example, if `lib-x` moves from `a` to `b`, the result is:

```json
[
  {"parent": "a", "child": "lib-x", "change": "removed"},
  {"parent": "b", "child": "lib-x", "change": "added"}
]
```

Text output uses `- a -> lib-x` and `+ b -> lib-x`. Edges include the virtual
root and are sorted by normalized parent and child. The comparison reads
two supported uv locks without resolving or installing anything. Flat pins
have no edges. Version-only changes are ignored, so `--fail-on-changes` exits
1 only for edge changes in this mode. Use `--detailed` or `--pep440` separately.

Use `diff --fail-on-changes` in CI when snapshots must match. It exits 0
for identical snapshots, 1 for differences, or 2 for invalid input. With
`--detailed`, role-only changes also count as differences. Text and JSON
output are unchanged, and without the flag a successful diff still exits 0.

The parser accepts uv lock version 1, revisions 0–5, for a **single virtual root
project** using the public PyPI registry. It requires a complete reachable
dependency graph, one exact version per package, universal Python wheels
(`py3-none-any` or `py2.py3-none-any`), and a simple Python lower bound
(`>=3.11`, optionally with an upper bound, e.g. `>=3.11,<3.14`).
If provided, a wheel's `size` must be a positive integer; it is not checked
against the artifact itself. Repeated wheel records for one artifact filename
must agree: identical repeats collapse into one record, distinct alternative
wheel filenames are all kept, and contradictory hashes for the same artifact
are rejected as ambiguous.
The virtual root is excluded from the package pins. The project directory is
copied for testing rather than installed automatically.

**Deliberate limits:** platform-specific/native wheels, environment or resolution
markers, extras, dependency groups, editable/workspace packages, alternative
indexes, git/local/URL sources, and unknown lock features are rejected instead
of guessed. Export a flat platform-specific dependency closure in these cases.
Use the same project and Python range for both locks; mixed formats can be
compared with `diff` but cannot be executed by `bisect`. The probe interpreter must
satisfy the lock range. DepBisect itself still needs Python 3.11+ to read
uv locks, even if `--python` selects an older version for the tests.

This is a **name/version projection**, not `uv sync`: uv artifact hashes, source
URLs, and wheel selection are not enforced during installation. Use a trusted
wheelhouse containing the expected artifacts. The lock parser never downloads
or executes its URLs. An installer error or incompatible combination is UNKNOWN,
not evidence that a package caused a regression.

### Trace a dependency back to the project

Run `explain` on a supported uv lock (Python 3.11+). It reads the lock locally
without resolving, installing or running any dependency.

```console
$ python -m depbisect explain tests/fixtures/good.uv.lock idna
depbisect-lock-example -> idna
```

For each parent that depends on the package, `explain` shows one shortest
path from the project through that parent. Ties use alphabetical order by
normalized name. Paths never repeat a package, even in cycles. A direct
dependency can also appear through other parents. The command exits with
code 0 on success and 2 for an absent dependency or invalid lock.

Use `--json` for a normalized `target`, the root project (`root`), and the same
ordered `paths` as arrays of package names:

```bash
python -m depbisect explain tests/fixtures/good.uv.lock idna --json
```

### Reproduce a real-package behavior change

The checked-in fixtures are uv 0.13.15 lockfiles generated from public PyPI
metadata for certifi 2025.8.3 and idna 3.10 / 3.11. This example demonstrates a
version-specific exception contract on Python 3.12, **not an upstream bug claim**.
Download the public wheel artifacts first, then run the bisect entirely offline:

```bash
python -m pip download --only-binary=:all: --no-deps -d wheelhouse certifi==2025.8.3 idna==3.10
python -m pip download --only-binary=:all: --no-deps -d wheelhouse idna==3.11
python -m depbisect bisect tests/fixtures/good.uv.lock tests/fixtures/bad.uv.lock --project demo/uv-project --wheelhouse wheelhouse --execute --test python test_contract.py
```

This should isolate the idna change on Python 3.12. Unicode version behavior
can differ on other interpreters. The offline synthetic demo remains the
portable deterministic smoke test.

## What the result means

- FOUND: observed a failing subset and every one-change removal passed;
  **1-minimal under this test oracle**, not globally minimal or proof of blame.
- PARTIAL: a smaller failing set may exist; budget or unknown outcomes prevented
  verifying 1-minimality. No unknown result is treated as passing.
- BASELINE_NOT_PASSING / REGRESSION_NOT_REPRODUCED / NO_CHANGES: the boundary
  conditions for reliable isolation were not met.

For a PARTIAL result, the text report lists which single removals could not
be verified. In JSON, `unknown_removals` names changes whose removal was
probed and returned UNKNOWN. `budget_skipped_removals` names changes whose
removal could not be tested within the budget. For example, `["a"]` means
the check **without** the change to `a`. Both arrays refer only to the final
candidate. Skipped checks never contribute to the trial count or outcome totals.

Exit 0 means FOUND (or successful diff without `--fail-on-changes`); exit 2
means other bisect statuses or usage error. Installation failures, dependency
conflicts, subprocess timeouts and other test exit codes are UNKNOWN.

### Summarize a saved bisect report

Save the output of `bisect --json` as `report.json`, then run the following
command to print a Markdown summary.

```bash
python -m depbisect summarize report.json
```

The summary counts individual attempts, including repeats. It shows the
failing candidate when available and lists any UNKNOWN or skipped removal
checks. Review the package names and versions before sharing. The formatter
omits commands, paths, subprocess output and free-text reasons. It reads
only the saved report and never runs tests or posts the result.

A successful summary exits 0 for every bisect status. Unreadable files and
invalid reports exit 2.

### Verify the snapshots behind a saved report

Check whether two local files are the snapshots recorded in a saved bisect
report:

```bash
python -m depbisect verify-report report.json good.txt bad.txt
```

The command compares the SHA-256 of each file's bytes with
`inputs.good_sha256` and `inputs.bad_sha256`, and points out swapped files.
Add `--json` for the recorded and actual hashes. It doesn't parse or run the
snapshots, use the network or change any file.

Exit 0 means both files match, 1 means at least one doesn't, and 2 means an
unreadable file or a missing or invalid hash in the report. A mismatch only
means that the bytes differ: a comment or line ending is enough, so it doesn't
show that the pins are different.

### Compare two saved reports

Compare the evidence in two saved bisect reports, for example before and after
a change to the test command:

```bash
python -m depbisect compare-reports first.json second.json
```

The command compares the result status, the candidate changes, the attempt
counts and outcome totals, the recorded snapshot hashes and the runtime
metadata (`depbisect_version`, `python_version`, `python_implementation`, `os`,
`architecture`, `index_mode` and any recorded exit-code sets). When the
recorded snapshot hashes differ, it warns that matching fields do not show
equivalent behavior instead of claiming the runs agree, and it points out
reports whose good and bad snapshots are swapped. Plain and
`--report-version 1` reports are both accepted, including files written by
`--save-report`. It reads only the two files: it parses no snapshots, runs no
probes and changes nothing.

Exit 0 means every compared field matches, 1 means at least one field differs,
and 2 means an unreadable file, a report that is not a bisect report, or extra
arguments. Add `--json` for the same comparison as a machine-readable object.

## Safety

Only run **trusted test code and wheels**. This CLI requires `--execute`
and never invokes a shell implicitly. Each candidate gets a fresh venv,
temporary copied project (common private/build files and symlinks excluded),
temporary home directory, minimized subprocess environment and no implicit
pip index access. It does not modify the original checkout or write to GitHub.
These controls are **not a security sandbox**: code could still access your
host/network. Use a dedicated container or disposable VM for untrusted
packages; do not rely on the filename exclusions to sanitize a project.
Raw subprocess output is deliberately not saved or printed. Timeouts
apply per subprocess, not to total runtime or arbitrary descendants;
run trust-bound workloads.

## Development

```bash
python -m unittest discover -s tests -v
```

The full test suite and offline demo run on Linux (Python 3.10, 3.12, and 3.13).
A separate Windows/macOS smoke matrix on Python 3.12 runs the path and fresh
venv CLI checks, followed by the same bundled offline bisect using generated
pure-Python wheels. To reproduce that narrow check locally:

```bash
python -m unittest discover -s tests -p test_platform_smoke.py -v
python demo/make_wheels.py
python -m depbisect bisect demo/good.txt demo/bad.txt --project demo/project --wheelhouse demo/wheelhouse --execute --test python test_regression.py
```

Windows uses `Scripts/python.exe` inside a copied venv; macOS and Linux use
`bin/python` with symlinks. The smoke test exercises spaces in paths and
the CLI's explicit interpreter selection without executing a shell. The
bundled demo uses local pure-Python wheels only; native wheel compatibility,
arbitrary shell commands and the full suite on every platform are outside
this narrow matrix. Report any platform-specific failures with their runner
OS, Python version and reproducible steps so they can be fixed separately.

Next steps include environment-aware lock resolution, stronger artifact hash
verification, repeat/flakiness detection, resumable caches and container execution.

### Core benchmarks

Run `python -m demo.benchmark_core` from the checkout for a reproducible,
offline benchmark of the reducer without creating environments or running
subprocesses. It uses synthetic snapshots of 16, 64 and 256 changes, a sparse
two-package interaction and a dense size-threshold failure, with tight and
ample probe budgets. Each case prints the actual probe count, result status,
candidate size and median reducer overhead over five runs (total elapsed
search time minus recorded callback durations). The script checks that the
probe trace is deterministic, contains no duplicates, stays within budget
and supports any claimed minimality. Timing is descriptive, not a CI gate.

### Runtime context in bisect reports

`bisect --json` includes a `runtime` object alongside `inputs`. Compare
`depbisect_version`, `python_version`, `python_implementation`, `os` and
`architecture` when identical snapshots give different results. The
`index_mode` field is `offline` by default or `allow-index` when explicitly
enabled. It describes permission to use the index, not whether a download occurred.

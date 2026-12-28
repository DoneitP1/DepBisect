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

By default, the Python running DepBisect creates each fresh virtual
environment. To test another installed version, pass a trusted executable
path such as `--python /opt/python3.12/bin/python` before `--test` on
`probe` or `bisect`. Use `--test python` to run the environment's Python.
DepBisect checks the executable after `--execute` and reports the selected
runtime in `--json`. It never downloads Python or searches `PATH` for it.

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

If a test wrapper uses other codes, map them with `--pass-codes` and
`--fail-codes` on `bisect` or `probe`. Each takes comma-separated codes from
0 to 255 and replaces its default (0 for pass, 1 for fail):

```bash
python -m depbisect probe good.txt --project ./my-test-project --wheelhouse ./trusted-wheels --execute --pass-codes 0,5 --fail-codes 2 --test ./run-tests.sh
```

Any other test exit stays UNKNOWN, and a code cannot be in both sets. The
mapping covers the test command only: setup, installation and dependency check
failures, timeouts and tests killed by a signal are always UNKNOWN. A custom
mapping is recorded in the `--json` report as `runtime.pass_codes` and
`runtime.fail_codes`. The exit codes of DepBisect itself do not change.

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
has no pins. The parts add up to slightly less than `duration_seconds`, which
also covers removing the temporary directory.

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
The single-snapshot `probe` command still runs exactly once.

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

### Errors as JSON

Add `--json-errors` to `diff`, `probe` or `bisect` when a script reads the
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
The human-readable `reason` and the repeated-candidate summaries are unchanged.

| Phase | Reason codes |
| --- | --- |
| `setup` | Project copy or environment creation errors use the shared codes below. |
| `install` | `install_failed` |
| `dependency_check` | `inconsistent_dependencies` |
| `test` | `test_passed`, `test_failed`, `unexpected_exit` |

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

Use `diff --fail-on-changes` in CI when snapshots must match. It exits 0
for identical snapshots, 1 for differences, or 2 for invalid input. With
`--detailed`, role-only changes also count as differences. Text and JSON
output are unchanged, and without the flag a successful diff still exits 0.

The parser accepts uv lock version 1, revisions 0–5, for a **single virtual root
project** using the public PyPI registry. It requires a complete reachable
dependency graph, one exact version per package, universal Python wheels
(`py3-none-any` or `py2.py3-none-any`), and a simple Python lower bound
(`>=3.11`, optionally with an upper bound, e.g. `>=3.11,<3.14`).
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

Next steps include environment-aware lock resolution, stronger artifact hash
verification, repeat/flakiness detection, resumable caches and container execution.

### Runtime context in bisect reports

`bisect --json` includes a `runtime` object alongside `inputs`. Compare
`depbisect_version`, `python_version`, `python_implementation`, `os` and
`architecture` when identical snapshots give different results. The
`index_mode` field is `offline` by default or `allow-index` when explicitly
enabled. It describes permission to use the index, not whether a download occurred.

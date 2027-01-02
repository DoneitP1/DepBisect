# Release notes

## Unreleased

- Exclude selected regular files from temporary project copies with repeatable `--exclude-file FILE` (#187).

## 0.6.0

DepBisect expands reproducible dependency regression searches and adds static snapshot and wheelhouse checks, richer reports, and more flexible test environments. The distribution remains `depbisect-cli` and the command remains `depbisect`.

### Search and evidence

- Limit changed packages with `bisect --include NAME`, share a total monotonic `--time-budget` and probe budget across a search, and use opt-in `--find-disjoint` to search remaining changes for additional failing groups (#92, #97).
- Use `bisect --scan-masked` to explore intermediate failing subsets when the selected full update passes; report incomplete scans and UNKNOWN evidence without claiming unobserved failures (#164).
- Record stable probe reason codes, repeated-candidate evidence, SHA-256 candidate fingerprints, per-phase probe durations and aggregate phase timing (#72, #75, #85, #93, #135, #156).
- Validate integer probe budgets and real, unique dependency changes. Distinguish unattempted boundaries from observed PASS, FAIL or UNKNOWN outcomes (#67, #71, #137).

### Snapshots and offline wheelhouses

- Add static `validate`, `capture`, `export-pins` and `explain` commands. Capture installed distribution metadata without importing those packages, optionally excluding named bootstrap tools. Export normalized dependency path targets, roots and ordered paths with `explain --json` (#70, #74, #86, #87, #154, #210).
- Normalize flat pins into canonical, sorted, comment-free UTF-8/LF output while retaining version spelling. Optionally save a new file and report the SHA-256 of its exact bytes (#157).
- Support explicit per-input format overrides, stdin snapshots, optional PEP 440 equivalent-version comparisons, CI-friendly `diff --fail-on-changes`, and uv dependency-edge comparisons with `diff --edges` (#69, #78, #88, #102, #150).
- Inventory required local wheels with `check-wheelhouse`; optionally report unused filenames, check interpreter/ABI/platform compatibility with `--check-tags`, and verify exact locked artifact names and SHA-256 digests with `--verify-hashes`. Improve malformed wheel size, conflicting digest, equivalent Python bound, invalid pin version and UTF-8 diagnostics (#73, #102, #136, #139, #143, #161, #163, #181, #183). Default filename-only behavior is unchanged. These static checks do not install wheels, guarantee successful installation, or enforce lock hashes during probes.

### Reports and test environments

- Add opt-in versioned JSON results, structured input errors and exclusive `--save-report FILE` output. Save a versioned report without switching terminal output to JSON; existing unversioned output and exit-code conventions remain (#84, #102, #149, #197).
- Render saved bisect reports as Markdown with `summarize`; verify original snapshot bytes with `verify-report` (#77, #141).
- Compare statuses, candidate changes, attempt outcomes, hashes and runtime metadata in saved reports using `compare-reports`. Warn when recorded inputs differ or were swapped; support plain and version 1 JSON without rerunning probes (#204).
- Select a trusted Python executable, run tests in a project subdirectory, exclude selected directories from temporary project copies and customize PASS and FAIL exit codes (#76, #94, #102).
- Avoid nested probe temporary-directory copies; verify the selected Python can bootstrap pip; give probe subprocesses empty stdin instead of inheriting interactive input (#79, #82, #146, #147).
- Resolve relative Windows executables in the temporary project copy even without a project subdirectory. Missing test executables now return UNKNOWN with `test_command_not_found` (#202, #205).

### Testing and packaging

- Add deterministic reduction and snapshot round-trip invariants, repeated offline demonstrations, timing/budget checks, and Windows/macOS CLI smoke coverage (#68, #83, #95, #103, #140, #145, #155).
- Build and test wheel and source distributions in CI; add Linux Python 3.13 full tests and offline demo, alongside 3.10/3.12, plus isolated tests both with and without the optional `pep440` extra (#88, #96, #206, #207). Keep Python requirement at 3.10+ (3.11+ for uv lock parsing). Optional PEP 440 comparisons and wheelhouse inventory use `packaging` via that extra.

Thanks to everyone who contributed fixes, features, tests and reviews for this release.

## 0.5.0

- Add opt-in `bisect --repeats N` for candidate stability checks (#2).
  Preserve individual observations, aggregate unanimous outcomes, classify
  mixed outcomes as UNKNOWN, and enforce the execution budget.
- Validate declared virtual-root `metadata.requires-dist` names against
  dependency edges (#14), without rejecting repeated non-root constraints.
  Thanks to [namanraii](https://github.com/DoneitP1/DepBisect/pull/22)
  for the earlier investigation and proposed implementation.
- Keep the `depbisect-cli` distribution and `depbisect` command.

## 0.3.0

DepBisect isolates dependency regressions using fresh virtual environments
and the user's test oracle. This release retains the supported exact flat
pin format and the restricted uv.lock projection. It does not resolve
packages, verify uv artifact hashes, or provide a security sandbox.

### New features

- Export the complete observed failing dependency snapshot with
  `bisect --write-candidate FILE`, or replay an exact snapshot once with
  `probe SNAPSHOT` (PASS=0, FAIL=1, UNKNOWN=2).
- Select flat or uv input explicitly with `--input-format`.
- Compare direct and transitive dependency roles with `diff --detailed`,
  including role-only changes between compatible uv locks.
- Optional live probe progress on stderr, without changing JSON stdout.
- Report elapsed probe seconds, runtime context and snapshot hashes from the
  original parsed bytes.
- Explain incomplete minimality verification by distinguishing actual
  UNKNOWN removals from untested removals when the probe budget is exhausted.

### Fixes and efficiency

- Distinguish installation, dependency-check and test timeouts.
- Reject non-finite and nonpositive timeout values before executing probes.
- Accept an optional UTF-8 BOM in flat snapshots while retaining validation.
- Reject malformed package names before normalization.
- Skip an explicitly selected nested wheelhouse when copying the test
  project; preserve neighboring files and original wheels.

### Packaging

The distribution name is `depbisect-cli`. The Python module and
command-line entry point remain `depbisect`. Requires Python 3.10 or later
(3.11 or later for uv lock parsing), pip and venv. There are no third-party
runtime dependencies.

### Community contributions

Thanks to the contributors whose work is included in these changes:
[lord7a7](https://github.com/DoneitP1/DepBisect/pull/3),
[pigvar](https://github.com/DoneitP1/DepBisect/pull/7),
[goooseby](https://github.com/DoneitP1/DepBisect/pull/8),
[Pybsama](https://github.com/DoneitP1/DepBisect/pull/19),
[namanraii](https://github.com/DoneitP1/DepBisect/pull/20),
[surya57596](https://github.com/DoneitP1/DepBisect/pull/21),
[BylerTeard](https://github.com/DoneitP1/DepBisect/pull/23),
[theworker02](https://github.com/DoneitP1/DepBisect/pull/26), and
[jinshanshan1237](https://github.com/DoneitP1/DepBisect/pull/27).

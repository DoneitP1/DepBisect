# Release notes

## Unreleased

- Add `check-range SNAPSHOT --require NAME<specifier>` to assert that selected
  pins fall within packaging version ranges, reporting absent pins,
  out-of-range versions and invalid specifiers separately without executing or
  resolving anything.
- Add `bisect --scan-masked` to explore intermediate failures when the
  selected update passes, reporting incomplete subset evidence (#129).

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

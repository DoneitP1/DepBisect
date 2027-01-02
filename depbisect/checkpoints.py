"""Local, append-only evidence for trusted, explicitly identified bisect runs."""
from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import sys

from .core import Outcome


def _line(data):
    return (json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _interpreter(path):
    executable = Path(path or sys.executable)
    digest = hashlib.sha256()
    with executable.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return [str(executable), str(executable.resolve()), digest.hexdigest()]


def _identity(args, runner, changes, runtime, inputs):
    # Hash potentially private inputs. Presentation and new search budgets
    # deliberately don't affect the meaning of a completed probe.
    config = {
        "inputs": inputs,
        "scope": [c.name for c in changes],
        "project": [str(runner.project), args.project_id, runner.project_subdir],
        "exclude_dirs": sorted(map(str, runner.exclude_dirs)),
        "oracle": [args.oracle_id, runner.command],
        "wheelhouse": str(runner.wheelhouse) if runner.wheelhouse else None,
        "runtime": {**runtime, **runner.exit_policy.metadata()},
        "python": _interpreter(runner.python),
        "selected_python": runner.python is not None,
        "timeout": runner.timeout,
        "repeats": args.repeats,
        "find_disjoint": args.find_disjoint,
        "scan_masked": args.scan_masked,
    }
    return hashlib.sha256(_line(config)).hexdigest()


class _Checkpoint:
    def __init__(self, changes, identity):
        self.positions = {change: index for index, change in enumerate(changes)}
        self.header = _line({"version": 1, "identity": identity})
        self.pending = {}
        self.reused = {}
        self.stream = None

    def _record(self, key, outcome):
        # Bind each complete record to its header as well as its contents.
        indices = [self.positions[c] for c in key]
        checksum = hashlib.sha256(self.header + _line([indices, outcome])).hexdigest()
        return _line([indices, outcome, checksum])

    def load(self, source, changes):
        with source.open("rb") as stream:
            if stream.readline() != self.header:
                raise ValueError("incompatible checkpoint: check inputs, identities, interpreter and settings")
            for line in stream:
                try:
                    indices, status, _ = json.loads(line)
                    if (not isinstance(indices, list) or status not in ("PASS", "FAIL")
                            or any(type(i) is not int or not 0 <= i < len(changes) for i in indices)
                            or indices != sorted(set(indices))):
                        raise ValueError
                    key = tuple(changes[i] for i in indices)
                    if key in self.pending or line != self._record(key, status):
                        raise ValueError
                except (ValueError, TypeError, RecursionError):
                    raise ValueError("invalid or incomplete checkpoint record") from None
                self.pending[key] = Outcome(status)

    def lookup(self, key):
        outcome = self.pending.pop(key, None)
        if outcome is not None:
            self.reused[key] = outcome
        return outcome

    def save(self, key, outcome):
        if self.stream is not None:
            self.stream.write(self._record(key, outcome))
            self.stream.flush()
            os.fsync(self.stream.fileno())


@contextmanager
def search_checkpoint(args, runner, changes, runtime, inputs):
    """Validate the entire input before creating a new, exclusively owned file."""
    state = _Checkpoint(changes, _identity(args, runner, changes, runtime, inputs))
    if args.resume is not None:
        state.load(args.resume, changes)
    destination = args.save_checkpoint
    with destination.open("xb") if destination is not None else nullcontext() as stream:
        if stream is not None:
            stream.write(state.header)
            for key, outcome in state.pending.items():
                stream.write(state._record(key, outcome))
            stream.flush()
            os.fsync(stream.fileno())
            state.stream = stream
        yield state

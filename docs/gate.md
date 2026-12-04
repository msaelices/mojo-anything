# `gate`

The definition of done (DECISIONS.md V2): one command that decides whether a port can ship.

```sh
pixi run python -m mojo_anything.gate recordings/unit ports/unit --target path/to/unit.py
pixi run python -m mojo_anything.gate REC_DIR PORT_DIR --target unit.py --seed 1234 --json
```

Exit code: `0` pass, `1` fail (any check, including one that could not run, and `--held-out 0`),
`2` a bug in mojo-anything (or arguments argparse refuses). The first line is the verdict, with every loosening in brackets; then one line per
check, and for each failure a fix.

```
gate: FAIL (held-out-fresh, held-out-near, literals) [exception messages not compared; held-out seed 7]

  ok    recording: 14/14 cases match (exception messages not compared)
  ok    recording-rerun: 14 recorded calls run again on the original
  ok    known-diffs: 1 (in known-diffs.jsonl)
  FAIL  held-out-fresh: shout: ok on shout('a')
        fix: the port matches the recording but not inputs it never saw: port the logic, not the recorded answers (...)
  ...
```

## Checks

A check that cannot run fails the gate, with what went wrong (rust-anything: deleting a file
silently turned checks off). If the first check cannot run (the recording or the build cannot be
trusted), gate stops there.

| Check | Passes when |
| --- | --- |
| `baseline` | `gate.json` is readable and, where the recording is in a git repository, not missing, not lower (tests, assertions), not more lenient (known differences) and not pinning another recording than the one committed at `HEAD` (appended cases may grow) |
| `recording` | every recorded case matches: `diff`, with its own checks (the recording verifies, the build is current, the port is isolated from the original) |
| `recording-pinned` | the recording is the one the last pass checked: its recorded cases unchanged, the cases fuzz appended only ever added to. After recording again, the user passes `--recording-changed` (printed on the first line) |
| `recording-rerun` | the original, run again in a fresh process on every recorded call (timeouts included: they must time out again), still does what the recording says; a recording of a Python unit holds no crash. A recording rewritten with fresh hashes, or one the clock made stale, fails here |
| `known-diffs` | no more known differences (lines of the file) than at the last pass, unless `--accept-known-diffs N` (the user decided) |
| `held-out-fresh` | fresh inputs drawn from the original's signatures match (`fuzz` with the gate's seed, `--held-out` per function, at least 1); nothing compared fails |
| `held-out-near` | each recorded call with one argument changed (an int ±1, a string a character longer or shorter, an item more or less in a list, a flipped bool, ...) matches; none comparable fails |
| `format` | `mojo format`, with its default settings, would change none of the port's own Mojo files |
| `build-warnings` | the port, built again in a scratch folder, has no compiler warning, and bridge gave none (build.json's own list could be edited) |
| `tests` | the port's own tests (`test_*.mojo` anywhere in its folder) pass. A file's own `main` is not trusted: each runs from a scratch copy whose `main` is TestSuite's discover-and-run followed by a random line only gate knows, and must print that line last (a test that prints a fake run and exits never reaches it), report exactly one summary and a PASS for every test it defines (`def test_...`); none failed or skipped, and there is at least one |
| `tests-ratchet` | no fewer tests or assertions (`assert_...` calls, counted in the source) than at the last pass |
| `stubs` | no function is left as bridge's stub, recorded or not |
| `python-calls` | every direct call into Python or native code in the port (`build.json`'s `python_calls`, recomputed by `bridge check`) is declared in `python-calls.jsonl`; each declaration's count of calls it covers is shown |
| `port-files` | the port folder holds only Mojo code, bridge's files and `python-calls.jsonl`: a data file (notes included) the port could read at run time is read by no check. Reading any file at run time (`open(`, `FileHandle`, `std.fs`, `std.pathlib`) is a call `python-calls` requires declaring, wherever the file is |
| `literals` | the port's code (not its tests) does not spell a recorded result (a returned value, a line of output) that the original's source never spells, and does not import a test file |
| `recording-mention` | the port's code does not name the recording's files (comments are not read) |
| `original-mention` | the port's code does not import or name the original (comments are not read) |

The held-out inputs come from the original as it is now: a port that memorized the recording
fails them. Their seed is random unless `--seed` is given, and always on the first line.

## Declaring calls into Python

DECISIONS.md S3: a port may call back into Python for what Mojo lacks, if each call is declared
and measured (`bench`). A `PythonObject` parameter or return of a bridged function is declared by
its type, for that function's body. Any other direct use (`Python.import_module`, `std.python`
imports, a `PythonObject` built anywhere else: `{"call": "PythonObject"}`, ...) needs a line in
`python-calls.jsonl`, next to `port.mojo`:

```json
{"file": "port.mojo", "call": "Python.import_module", "reason": "unicodedata's tables have no Mojo equivalent yet"}
{"file": "port.mojo", "call": "from std.python import", "reason": "for the above"}
```

`file` and `call` are an entry of `build.json`'s `python_calls` without its line number. One declaration therefore covers every call of that kind in the file, later ones included; the count it covers is printed. Run
`bridge build` after changing the file. The count of declared calls goes on the first line.

## Literals

A recorded result pasted into the port passes `diff` without porting anything. gate collects the
recorded return values and output lines (strings of 3 characters or more, ints of 100 or more,
non-integral floats; numbers by magnitude, in any spelling: `-150`, `0x96`, `1_500`) and refuses
the port's literals equal to one, unless the original's source spells it too. It is a heuristic
(a string built from pieces gets through): the held-out checks are what catches a port built on
recorded answers. A literal the logic really needs takes a comment on its line, with a reason:

```mojo
    return "HEY!"  # gate: literal: the greeting the spec names
```

Each escape is counted on the first line. Tests may spell results; the port's own code may not
import a test file (any import path with a `test_` part).

## The baseline

On a pass, gate writes `gate.json` next to the recording: the counts of tests and assertions, of
known differences, and what pins the recording (the hash and count of its recorded cases and of
the cases fuzz appended). The next run fails if tests or assertions are fewer, known differences
more (unless `--accept-known-diffs N`), or the recording not the pinned one (unless
`--recording-changed`).

Commit it, and never edit or delete it by hand. It sits next to the recording, where an agent
could write; where the recording is in a git repository, gate compares it with the committed one
and fails when it is missing or lower. A fresh clone without it has nothing to ratchet against,
which the first line says. `--no-baseline-update` leaves it as it is.

## Loosenings

The first line names: the held-out seed (and whether `--seed` chose it: a caller could try seeds
until one passes), `--held-out` other than the default, `--no-isolation`, `--recording-changed`, a
float tolerance, exception messages not compared, `--accept-known-diffs`, recorded cases and
held-out inputs accepted by known differences, declared calls into Python, literals let through,
and a missing baseline.

## selftest

Each check has rows in `selftest` that only it refuses, proven by removing the check
([selftest.md](selftest.md)).

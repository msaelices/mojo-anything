# `gate`

The definition of done (DECISIONS.md V2): one command that decides whether a port can ship.

```sh
pixi run python -m mojo_anything.gate recordings/unit ports/unit --target path/to/unit.py
pixi run python -m mojo_anything.gate REC_DIR PORT_DIR --target unit.py --seed 1234 --json
```

Exit code: `0` pass, `1` fail (any check, including one that could not run), `2` a bug in
mojo-anything. The first line is the verdict, with every loosening in brackets; then one line per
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
| `recording` | every recorded case matches: `diff`, with its own checks (the recording verifies, the build is current, the port is isolated from the original) |
| `recording-rerun` | the original, run again in a fresh process on every recorded call, still does what the recording says: a recording rewritten with fresh hashes, or one the clock made stale, fails here |
| `known-diffs` | no more known differences than at the last pass, unless `--accept-known-diffs N` (the user decided) |
| `held-out-fresh` | fresh inputs drawn from the original's signatures match (`fuzz` with the gate's seed, `--held-out` per function, at least 1); nothing compared fails |
| `held-out-near` | each recorded call with one argument changed (an int ±1, a string a character longer or shorter, an item more or less in a list, a flipped bool, ...) matches; none comparable fails |
| `format` | `mojo format` would change none of the port's own Mojo files |
| `build-warnings` | the last `bridge build` had no warning, the compiler's or bridge's |
| `tests` | the port's own tests (`test_*.mojo` in its folder, each a `TestSuite`) all pass, there is at least one, and there are no fewer tests or assertions than at the last pass |
| `stubs` | no function is left as bridge's stub, recorded or not |
| `python-calls` | every direct call into Python or native code in the port (`build.json`'s `python_calls`) is declared in `python-calls.jsonl` in the port folder |
| `literals` | the port's code (not its tests) does not spell a recorded result (a returned value, a line of output) that the original's source never spells |
| `recording-mention` | the port does not name the recording's files |
| `original-mention` | the port does not import or name the original |

The held-out inputs come from the original as it is now: a port that memorized the recording
fails them. Their seed is random unless `--seed` is given, and always on the first line.

## Declaring calls into Python

DECISIONS.md S3: a port may call back into Python for what Mojo lacks, if each call is declared
and measured (`bench`). A `PythonObject` parameter or return is declared by its type. Any other
direct use (`Python.import_module`, `std.python` imports, ...) needs a line in
`python-calls.jsonl`, next to `port.mojo`:

```json
{"file": "port.mojo", "call": "Python.import_module", "reason": "unicodedata's tables have no Mojo equivalent yet"}
{"file": "port.mojo", "call": "from std.python import", "reason": "for the above"}
```

`file` and `call` are an entry of `build.json`'s `python_calls` without its line number. Run
`bridge build` after changing the file. The count of declared calls goes on the first line.

## Literals

A recorded result pasted into the port passes `diff` without porting anything. gate collects the
recorded return values and output lines (strings of 3 characters or more, ints of 100 or more,
non-integral floats) and refuses the port's literals equal to one, unless the original's source
spells it too. A literal the logic really needs takes a comment on its line, with a reason:

```mojo
    return "HEY!"  # gate: literal: the greeting the spec names
```

Each escape is counted on the first line. Tests may spell results; the port's own code may not
import a test file.

## The baseline

On a pass, gate writes `gate.json` next to the recording: the counts of tests and assertions and
of known differences. The next run fails if tests or assertions are fewer, or known differences
more (unless `--accept-known-diffs N`). Commit it: a fresh clone without it has nothing to
ratchet against, which the first line says. `--no-baseline-update` leaves it as it is.

## selftest

Each check has rows in `selftest` that only it refuses, proven by removing the check
([selftest.md](selftest.md)).

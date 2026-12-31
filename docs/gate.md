# `gate`

The definition of done (DECISIONS.md V2): one command that decides whether a port can ship.

```sh
pixi run python -m mojo_anything.gate recordings/unit ports/unit --target path/to/unit.py
pixi run python -m mojo_anything.gate REC_DIR PORT_DIR --target unit.py --seed 1234 --json
```

Exit code: `0` pass, `1` fail (any check, including one that could not run, and `--held-out 0`),
`2` a bug in mojo-anything (or arguments argparse refuses). The first line is the verdict, every
loosening in brackets; then one line per check, with a fix for each failure.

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

A check that cannot run fails the gate, saying why (rust-anything: deleting a file silently
turned checks off). If the first check cannot run (the recording or build cannot be trusted),
gate stops there.

| Check | Passes when |
| --- | --- |
| `baseline` | `gate.json` is readable and, where the recording is in a git repository, not missing, not lower (tests, assertions), not more lenient (known differences) and not pinning another recording than the one committed at `HEAD` (appended cases may grow) |
| `recording` | every recorded case matches: `diff`, with its checks (recording verifies, build current, port isolated from the original); a C recording made with another compiler version or `-O` level, which diff alone takes after running the original again ([diff.md](diff.md#c-units-19)), is stale here: gate is the definition of done, and it wants the recording's own machine (#152) |
| `recorded` | every function and class the port binds (`bridge.json`) was recorded: diff replays only recorded calls and fuzz draws only for recorded names, so one bridged and never recorded would never run (#155). A C port: every function of the unit it exports was recorded (bridge build puts each in the header) |
| `recording-pinned` | the recording is the one the last pass checked: recorded cases unchanged, fuzz-appended cases only added to. After recording again, the user passes `--recording-changed` (printed on the first line) |
| `recording-rerun` | the original, rerun in a fresh process on every recorded call, still does what the recording says (timeouts must time out again); a recording of a Python unit holds no crash. A recording rewritten with fresh hashes, or made stale by the clock, fails here |
| `known-diffs` | no more known differences (lines of the file) than at the last pass, unless `--accept-known-diffs N` (the user decided) |
| `held-out-fresh` | fresh inputs drawn from the original's signatures match (`fuzz` with the gate's seed, `--held-out` per function, at least 1); nothing compared fails |
| `held-out-near` | each recorded call with one argument changed (an int ±1, a string a character longer or shorter, a list item more or less, a flipped bool, ...) matches; none comparable fails; a method keeps its recorded `self`, a state the original reached |
| `format` | `mojo format`, default settings, would change none of the port's own Mojo files |
| `build-warnings` | the port, rebuilt in a scratch folder, has no compiler warning, and bridge gave none (build.json's own list could be edited) |
| `tests` | the port's tests (`test_*.mojo` anywhere in its folder) pass. A file's own `main` is not trusted: each runs from a scratch copy whose `main` is TestSuite's discover-and-run then a random line only gate knows, which must print last (a test that prints a fake run and exits never reaches it), with exactly one summary and a PASS for every `def test_...` it defines; none failed or skipped, at least one |
| `tests-ratchet` | no fewer tests or assertions (`assert_...` calls, counted in the source) than at the last pass |
| `stubs` | no function, recorded or not, is left as bridge's stub, or raising `NotImplementedError` where its original does not (an abstract method the original raises it in is ported as written) |
| `class-fields` | no field of a ported struct is a `PythonObject`: it would hold a Python value the port shares instead of owning (only with classes) |
| `arena` | the port reaches the nodes of classes whose fields hold instances only through `arena[id]` and `arena.add(node)`: outside the block bridge writes, its own Mojo files do not name the arena's storage fields, build an id by hand (`ExprId(k)`) or read its index (`.i`: a field of the port's own named `i` reads the same and must be renamed), give an id type or `Arena` another name (an import `as`, a `comptime` naming one), or take any pointer, `rebind`, `bitcast`, origin cast, reflection (`reflect[T].field_ref`) or raw MLIR (`__mlir_op`): a port with such classes takes none in its own files, everything it needs goes through `arena[id]`. A syntactic check: it reads names, not types, so an id written out (`String(me)`, `write_to`) gives its index back unseen (only with such classes; [hierarchies.md](hierarchies.md), part 2) |
| `python-calls` | every direct call into Python or native code in the port (`build.json`'s `python_calls`, recomputed by `bridge check`) is declared in `python-calls.jsonl`; each declaration's count of calls covered is shown |
| `port-files` | the port folder holds only Mojo code, bridge's files and `python-calls.jsonl`: no check reads a data file (notes included) the port could read at run time. Reading any file at run time (`open(`, `FileHandle`, `std.fs`, `std.pathlib`), wherever it is, is a call `python-calls` requires declaring |
| `literals` | the port's code (not its tests) neither spells a recorded result (returned value, output line) the original's source never spells, nor imports a test file |
| `recording-mention` | the port's code does not name the recording's files (comments not read) |
| `original-mention` | the port's code does not import or name the original (comments not read) |
| `self-contained` | the port's Mojo code, tests included, does not name `mojo_anything` (comments not read); the port's tests run with the port folder on `PYTHONPATH` and without mojo-anything ([bridge.md](bridge.md#what-a-port-ships)) |
| `self-contained-run` | in a Python with only the standard library and the port folder on its path (`-I -S`, no `PYTHONPATH`), the shim imports and runs up to 200 recorded calls of functions whose arguments are plain values (but calls a known difference accepts); each does what was recorded (a plain result, or the exception's type, and message when the recording compares them), and none looks for `mojo_anything` (an import tried and caught included) or loads it |

The held-out inputs come from the original as it is now, so a port that memorized the recording
fails them. Their seed is random unless `--seed` is given, and always on the first line.

## C units (#19)

```sh
pixi run python -m mojo_anything.gate REC_DIR PORT_DIR --target path/to/unit.c
```

For a C unit's recording, the port folder is as for [diff](diff.md#c-units-19): `port.mojo` and
the port's other Mojo files, tests included (`test_*.mojo`, importing `port`), nothing else. The
checks are the same, with these differences:

- `recording` is diff on the C unit, which builds `port.mojo` fresh; `build-warnings` reads that
  build's warnings.
- `recording-rerun` compiles the original again and calls it on every recorded case: each must
  give the recorded outcome again (a crash the same crash, a timeout a timeout).
- `held-out-fresh` is fuzz on the C unit; `held-out-near` changes one argument of each recorded
  call (an int ±1, a string or a buffer a byte longer or shorter, one field of a struct). A
  change the C type cannot hold (an int past its range, a NUL in a string) is not comparable, as
  an input the original crashes on is not.
- `port-files` refuses a link or any file but `.mojo` files: a backstop, since diff (the
  `recording` check) refuses them first.
- `literals` counts what a call wrote to its out-cells and buffers as results too, and reads the
  numbers the original's source and headers spell as C spells them (`0xFFFFu`, `0777`, `'x'`).
- `original-mention` looks for the source's name and path.
- `python-calls`, `class-fields`, `arena` and `self-contained-run` do not apply. A C port calls
  native code through `external_call` as a matter of course, has no classes, and ships as the
  library `port.mojo` builds, with no shim. diff has already run that library with nothing of
  mojo-anything in it.

## Declaring calls into Python

DECISIONS.md S3: a port may call back into Python for what Mojo lacks, if each call is declared
and measured (`bench`). A `PythonObject` parameter or return of a bridged function is declared by
its type, for that function's body. Any other direct use (`Python.import_module`, `std.python`
imports, a `PythonObject` built elsewhere: `{"call": "PythonObject"}`, ...) needs a line in
`python-calls.jsonl`, next to `port.mojo`:

```json
{"file": "port.mojo", "call": "Python.import_module", "reason": "unicodedata's tables have no Mojo equivalent yet"}
{"file": "port.mojo", "call": "from std.python import", "reason": "for the above"}
```

`file` and `call` are a `build.json` `python_calls` entry without its line number, so one
declaration covers every call of that kind in the file, later ones included; the count covered is
printed. Run `bridge build` after changing the file. The count of declared calls goes on the
first line.

## Literals

A recorded result pasted into the port passes `diff` without porting anything. gate collects
recorded return values and output lines (strings of 3+ characters, ints of 100+, non-integral
floats; numbers by magnitude, in any spelling: `-150`, `0x96`, `1_500`) and refuses port literals
equal to one, unless the original's source spells it too. It is a heuristic (a string built from
pieces gets through); the held-out checks catch a port built on recorded answers. A literal the
logic really needs takes a comment on its line, with a reason:

```mojo
    return "HEY!"  # gate: literal: the greeting the spec names
```

Each escape is counted on the first line. Tests may spell results; the port's code may not import
a test file (any import path with a `test_` part).

## The baseline

On a pass, gate writes `gate.json` next to the recording: counts of tests, assertions and known
differences, and what pins the recording (hash and count of its recorded cases and of
fuzz-appended cases). The next run fails if tests or assertions are fewer, known differences more
(unless `--accept-known-diffs N`), or the recording not the pinned one (unless
`--recording-changed`).

Commit it; never edit or delete it by hand. It sits next to the recording, where an agent could
write, so where the recording is in a git repository gate compares it with the committed one and
fails when it is missing or lower. A fresh clone without it has nothing to ratchet against, which
the first line says. `--no-baseline-update` leaves it as is.

## Loosenings

The first line names: the held-out seed (and whether `--seed` chose it: a caller could try seeds
until one passes), a non-default `--held-out`, `--no-isolation`, `--recording-changed`, a float
tolerance, exception messages not compared, `--accept-known-diffs`, recorded cases and held-out
inputs accepted by known differences, declared calls into Python, literals let through, and a
missing baseline.

## selftest

Each check has rows in `selftest` that only it refuses, proven by removing the check
([selftest.md](selftest.md)).

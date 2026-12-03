# `fuzz`

Finds differences the recording did not cover: fresh inputs go through the original and the
port, compared exactly as `diff` compares a recorded case.

```sh
pixi run python -m mojo_anything.fuzz recordings/unit ports/unit --target path/to/unit.py
pixi run python -m mojo_anything.fuzz REC_DIR PORT_DIR --target unit.py --seed 1234 --examples 300
pixi run python -m mojo_anything.fuzz REC_DIR PORT_DIR --target unit.py --append   # add what it finds to the recording
```

Exit code: `0` no difference, `1` a difference (or a function with nothing compared), `2` fuzz
could not run.

## Before anything runs

The same checks as `diff` ([diff.md](diff.md#before-anything-runs)): the recording verifies
against the original, the port folder is what `bridge build` made, and OS isolation is
available (`--no-isolation` otherwise, printed on the first line). The port runs in the same
isolated process as for `diff`.

## What it draws

For every recorded function the port has, Hypothesis draws arguments from the original's
signature: its type hints, or what `record` infers without them (a default's type, arithmetic in
the body, otherwise a mix of types). Only values the signature allows are drawn, mixed with the
edge values `record` walks (0, -1, 2**63, NaN, -0.0, empty and non-ASCII strings, ...).
Parameters with a default are sometimes left out.

A drawn input the original crashes or times out on is not compared. A function where nothing
could be compared fails the verdict, and comparing nothing at all is an error: "0 compared" is
never a pass.

## What it reports

A difference is shrunk by Hypothesis to a minimal input, run on the original again in a fresh
process (it is reported only if the original does the same again), and printed with a line ready
for `inputs.jsonl`:

```
fuzz: seed 20261203, up to 100 inputs per function: 518 compared in 5 functions; 1 differ

add: ok
  add(0, 9007199254740992)
    ok: 9007199254740992 expected, got 0
  inputs.jsonl: {"fn": "add", "args": [0, 9007199254740992], "kwargs": {}}
```

(A port that adds in 32 bits. Shrinking prefers the edge values, here 2**53, over arbitrary
ints, so the input is small in Hypothesis's terms rather than the smallest failing number.)

After a difference, fuzz keeps looking in the same function for other kinds (another channel:
`ok`, `stdout`, `outcome`, `port refused`, ...), up to five per function, so one difference does
not hide another.

`known-diffs.jsonl` applies as in `diff`: an `int-beyond-i64` line, for one, stops fuzz from
reporting the port's 64-bit `Int` refusing larger ints.

`--json` prints `verdict`, `seed`, `examples`, `isolated`, `compared` and `undefined` (per
function), `found` (with `inputs_line` and `appended`), `unstable`, `missing`, `not_compared`
and `warnings`.

## Seeds

The seed is random unless `--seed` is given, and always printed on the first line: pass it back to
repeat a run, input for input. Tests and `gate` pin it.

## Adding what it found to the recording

`--append` adds each confirmed difference to the recording as a case with `"src": "fuzz"`: the
original's behavior on that input, from the run fuzz made. `diff` replays it from then on. A call
already in the recording is not added again. The recording's sidecar accounts for appended cases
apart from recorded ones ([cases-schema.md](cases-schema.md)), so they cannot be edited later
either.

The append keeps `cases.jsonl.bak` and `recording.json.bak` while it replaces the two files. If
it is interrupted, fuzz puts the backups back. If the process is killed, the next fuzz run
finishes or undoes the append before anything else (and says so).

## Limits

- One process runs the original for all drawn inputs; functions `record` found to depend on
  state left by earlier calls are not in the recording, so they are not fuzzed either.
- A function that takes a callback or an object of its own class has no strategy: `record`
  leaves it out, and fuzz with it.

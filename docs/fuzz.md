# `fuzz`

Finds differences the recording missed: fresh inputs go through the original and the port,
compared exactly as `diff` compares a recorded case.

```sh
pixi run python -m mojo_anything.fuzz recordings/unit ports/unit --target path/to/unit.py
pixi run python -m mojo_anything.fuzz REC_DIR PORT_DIR --target unit.py --seed 1234 --examples 300
pixi run python -m mojo_anything.fuzz REC_DIR PORT_DIR --target unit.py --append   # add what it finds to the recording
```

Exit code: `0` no difference, `1` a difference (or a function with nothing compared), `2` could
not run.

## Before anything runs

The checks of `diff` ([diff.md](diff.md#before-anything-runs)): the recording verifies against the original, the port
folder is what `bridge build` made, OS isolation is available (else `--no-isolation`, printed on
the first line). The port runs isolated as for `diff`. In a `recording@4`
([hierarchies.md](hierarchies.md), part 2) fresh calls are numbered as the recording's, a sequence
on one node a step at a time, and a step is now and then given its own node, or one of its
fields' nodes, again.

## What it draws

For each recorded function the port has, Hypothesis draws arguments the original's signature
allows: from its type hints, or what `record` infers (a default's type, arithmetic in the body,
else a mix of types), mixed with `record`'s edge values (0, -1, 2**63, NaN, -0.0, empty and
non-ASCII strings, ...). Parameters with a default are sometimes left out. An `array.array`
parameter gets arrays of the typecode the recording holds (`unit.arrays`), a `memoryview` one views
over such arrays, a NumPy array one new arrays of its recorded dtype; a recording without one is refused: record again.

For each recorded class, fuzz plans fresh sequences as `record` does (a constructor, then
methods), with its own seed, runs them on the original, and compares each call on the port from
the state the original was in. A difference is confirmed on an instance rebuilt from that state in
fresh processes; the report shows the sequence that reached it, as an `inputs.jsonl` line
(`{"seq": ...}`) that `record --inputs` takes. A sequence with a call record cannot hold (its
result, its arguments or the state it leaves) is not compared, and counts against that call
(`Box.get`, not the constructor); one that times out or crashes counts against the
constructor, as no call is named.

Inputs the original crashes or times out on are not compared. A function with nothing compared
fails, and nothing compared at all is an error: "0 compared" is never a pass.

## What it reports

A difference is shrunk to a minimal input, rerun on the original twice in a fresh process, and
printed with a line ready for `inputs.jsonl`. If the original then behaves differently (it
depends on more than its arguments, such as set order), the input is **inconclusive**: the
verdict fails, since fuzz cannot tell whether the port is right, and fuzz keeps looking for
differences of that kind on other inputs.

```
fuzz: seed 20261203, up to 100 inputs per function: 518 compared in 5 functions; 1 differ (17 differences accepted by known-diffs.jsonl; exception messages not compared)

  add: 118 compared, 17 accepted
  greet: 100 compared
  safe_div: 100 compared
  scale: 100 compared
  shout: 100 compared

add: ok
  add(0, 9007199254740992)
    ok: 9007199254740992 expected, got 0
  inputs.jsonl: {"fn": "add", "args": [0, 9007199254740992], "kwargs": {}}
```

(A port that adds in 32 bits. Shrinking prefers edge values, here 2**53, so the input is small in
Hypothesis's terms, not the smallest failing number.)

The first line names all that loosened the verdict: accepted known differences (distinct
inputs), inputs not compared (the original crashed, timed out or gave a value record cannot hold),
a float tolerance, exception messages not compared, a `--timeout` override, `--no-isolation`.
Counts per function follow; a function where most inputs were not compared is flagged, as fuzz
says little about it. An input where the original shares a list the port would copy (a row twice
in its result or a field, a row of an argument, a list argument returned itself), or an
instance it was given (a method that changes it, or returns it itself), or where a method changes
state outside the fields (a module global, a class attribute) or hands out its instance or a
field's container, is not skipped: it fails the verdict, with why.

After a difference, fuzz keeps looking in that function for other kinds (another channel: `ok`,
`stdout`, `outcome`, `port refused`, ...), up to five per function, so one does not hide another.

`known-diffs.jsonl` applies as in `diff`: an `int-beyond-i64` line, for one, stops fuzz
reporting the port's 64-bit `Int` refusing larger ints.

`--json` prints `verdict`, `seed`, `examples`, `isolated`, `compared` and `undefined` (per
function), `found` (with `inputs_line` and `appended`), `unstable`, `missing`, `not_compared`
and `warnings`.

## Seeds

Random unless `--seed` is given, and always printed on the first line: pass it back to repeat a
run input for input, with the same Hypothesis version (pinned in `pixi.lock`). The tests pin it.

## Adding what it found to the recording

`--append` adds each confirmed difference as a case with `"src": "fuzz"` (the original's behavior
from fuzz's run), which `diff` then replays. Skipped: a call already recorded, and one that read a file or tried
to import a module outside the recording's fingerprint, with the reason printed (it would not go
stale when that file changes; put the input in `inputs.jsonl` and record again). The sidecar accounts for appended cases apart from recorded ones
([cases-schema.md](cases-schema.md)), so they cannot be edited later either.

The append keeps `cases.jsonl.bak` and `recording.json.bak` while it replaces the two files. If
interrupted, fuzz restores them; if killed, the next fuzz run finishes or undoes the append first
(and says so).

## C units (#19)

```sh
pixi run python -m mojo_anything.fuzz REC_DIR PORT_DIR --target path/to/unit.c
```

A recording made with another compiler version or `-O` level is stale for fuzz, as for gate: diff
alone takes it, after running the original again ([diff.md](diff.md#c-units-19), #152). fuzz would
append what the original does here to a recording made elsewhere.

For a C unit's recording, the port folder is as for [diff](diff.md#c-units-19): `port.mojo`,
built every run and run isolated in the C worker. The original is compiled again as record
compiles it, in a scratch folder the port cannot read, and called in its own worker. Each recorded
function the port exports gets arguments drawn from its C types: an integer anywhere in its
type's range or at its edges, a float of its width (NaN and infinities too), a `const char *` as
bytes without NUL, a buffer as up to 300 bytes (a bytearray when not `const`), an out-cell's value,
a struct's fields; integers, floats, strings and buffers come at record's edge values too
(`-0.0`, NaN, the type's limits, `bytes(range(256))`). Each input is compared as diff compares a case (value, `errno`, stdout, buffers
and out-cells after the call); inputs the original crashes or times out on are not compared
(undefined behaviour). A difference is shrunk, confirmed in two fresh workers of the original,
and `--append` adds it as a `"src": "fuzz"` case (not one whose output is not UTF-8: a recording
holds text; it is printed). A function the port does not export is listed as missing, and fails
the run. The port cannot read the original's build here, nor those other runs left in the
temporary folder (`mojo-anything-c*`). Every NaN reaches the C code as the positive quiet NaN:
the case format does not keep a NaN's sign or payload, so a port that differs only there is not
found.

## Limits

- One process runs the original for all inputs; functions `record` found to depend on state
  from earlier calls are not recorded, so not fuzzed.
- Parameters are passed positionally (keyword-only ones by keyword): passing a
  positional-or-keyword parameter by keyword is not drawn.
- A function taking a callback or an object of its own class has no strategy: `record` leaves it
  out, and so does fuzz.

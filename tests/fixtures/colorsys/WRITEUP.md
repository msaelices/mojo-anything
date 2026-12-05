# CPython's `colorsys`, ported to Mojo: a regression fixture

> **Not a demo, and not to be used.** The port is correct but slower than the original (each call
> does less work than crossing the bridge; `analyze --speed` says so up front). It was the first
> real port (#16), kept here because it exercises what was hard to get right, and
> `tests/test_colorsys_regression.py` checks on every run that it still matches: every recorded
> case and 100 fresh inputs per function. Ports chosen for speed are in `demo/`.

The first real port (issue #16): CPython 3.13's `Lib/colorsys.py`, unchanged, taken through the
whole loop. Folders:

| Folder | What |
| --- | --- |
| `original/` | `colorsys.py` as CPython ships it (PSF license, see `NOTICE.md`) |
| `port/` | `port.mojo` (the port), `test_colorsys.mojo` (its tests), and what bridge generates |
| `recording/` | 1208 recorded cases (gate's baseline is not kept: the test runs diff and fuzz) |
| `inputs.jsonl` | 8 calls added to the generated ones (`record --inputs`): results that stay ints, and ints a `Float64` cannot hold (4 of them only the exact-int path gets right) |

## The verdict (when it was ported, #16)

```
gate: PASS [held-out seed 1512284759; --recording-changed: the recording is not checked against the last pass's; exception messages not compared]
```

(`--recording-changed` because the review added `inputs.jsonl` and the unit was recorded again.
Gate's baseline is not kept here: the regression test runs diff and fuzz instead.)

- **Every recorded case matches exactly**: 1208 of 1208, **no float tolerance**. diff compares
  floats exactly and by type: `1` and `1.0` differ, `-0.0` and `0.0` differ, NaN matches NaN.
- **Held-out inputs**: 300 fresh and 1181 near-recorded calls match; `fuzz` with 500 inputs
  per function (3000) found no difference.
- **No loosening** other than what record does by default: exception *types* are compared, not
  their messages (`ZeroDivisionError` matches whether Python said "division by zero" or "float
  division by zero"). Recording with `--messages` would need the port to track which operand of
  each division was an int.
- No known differences, no calls into Python to declare, no literal escapes; 6 tests, 26
  assertions.

To check it again (from the repo root): `pixi run pytest tests/test_colorsys_regression.py`. It
builds a copy of the fixture in a temporary folder, so the repo stays as it is; building or
gating in place would rewrite `port/build.json` and write a `gate.json`.

## The port

colorsys has no type hints, and its callers pass ints and floats alike. Three things in it are
not plain float arithmetic, and the recording has cases that only a port handling each gets
right (`inputs.jsonl` adds the ones generation did not reach: without the exact-int path below, 4
recorded cases differ):

1. **Results that are an argument, as it was.** `rgb_to_hsv` returns the largest argument as
   `v`, `hsv_to_rgb` returns `v`, and both `hsv_to_rgb` and `hls_to_rgb` return their argument
   three times when the saturation is 0. `rgb_to_hsv(1, 1, 1)` is `(0.0, 0.0, 1)`: an int.
2. **Arithmetic on ints.** `hls_to_rgb(0, 1, 2)` computes `m2 = l + s - (l * s)` on ints, and
   returns it: `(1, 1.0, 1.0)`. `maxc - minc` and `(maxc - r) / rangec` are exact int
   arithmetic and correctly rounded int division in Python.
3. **Ints beyond 64 bits.** The recording passes values up to `2**70`.

So the parameters and results are `PythonObject` (results as `Tuple[PythonObject, PythonObject,
PythonObject]`), declared by the signatures, and the work runs on `Float64`:

- while every argument is at most 2**52 in size, Python's int arithmetic here is exact in
  `Float64`, and int / int rounds the same; a returned argument is the caller's own object;
- beyond that, the few operations Python does on exact ints run on the `PythonObject`s (inside
  the bridged functions, so the signatures declare them); everything else stays `Float64`;
- whether `l` and `s` are ints (for `m2`) is asked only in that branch of `hls_to_rgb`, through
  `bit_length`, which only ints have: `Int(py=1.5)` is 1, so a conversion cannot tell.

Python's `%` on floats, `int()` of a float and its `OverflowError`/`ValueError`, and the
division by zero Python raises are written out (`_mod1`, the end of `hsv_to_rgb`, `_div`).

### Its domain

The port matches the original on ints (bools included) and floats whose values a `Float64` can
hold, that is ints below 2**1024 in size: the review compared 85,000 boundary combinations and
30,000 random inputs per function and found no difference there. Outside it, the port differs:

- **ints of 2**1024 and more**: every function converts its arguments to `Float64` first, which
  fails, where the original uses some only as ints (`rgb_to_hsv(2**1100, 0, 0)` works in
  Python); and an error Python raises inside the port's `PythonObject` arithmetic reaches the
  caller as `PortError`, not its own class (#48);
- **other types**: `Fraction`, `Decimal`, complex numbers, strings where Python ignores the
  argument. The parameters are `PythonObject`, so nothing refuses them: some give a result
  where Python raises, some a float where Python keeps a `Fraction`.

Neither occurs in the recording or in what `fuzz` draws (ints and floats), so `gate` does not see
them. A caller passing such values keeps the original.

## Bench

`bench`, bridge included, one pinned CPU, the 200 recorded calls of each function:

| Function | Original | Port | Speedup |
| --- | ---: | ---: | ---: |
| `rgb_to_yiq` | 255 ns | 389 ns | 0.65x |
| `yiq_to_rgb` | 329 ns | 393 ns | 0.84x |
| `rgb_to_hls` | 511 ns | 677 ns | 0.75x |
| `hls_to_rgb` | 510 ns | 803 ns | 0.63x |
| `rgb_to_hsv` | 440 ns | 669 ns | 0.65x |
| `hsv_to_rgb` | 346 ns | 526 ns | 0.66x |

**The port is slower.** Each original call does a few hundred nanoseconds of work, less than
one crossing of the bridge costs (converting three `PythonObject`s in and a tuple out, through
the shim). For each function it finds slower, bench says so: "port it together with its caller,
or pass the work in batches" (one run of the review timed `rgb_to_hls` as "same", within the
margin). colorsys is the right first port for checking the loop (rust-anything used it
too), and the wrong one for speed: a function worth porting for speed does much more work per
call than it takes to cross the bridge.

## What broke in the tooling, and what was done

| What | Done |
| --- | --- |
| **Fused multiply-add.** The first diff had 140 cases off in the last digit. `mojo build` fuses `a * b + c` into one FMA by default (`--fp-mode contract=fast`); Python rounds twice. | Fixed: bridge and gate build ports with `--fp-mode contract=off`, and gate runs the port's tests with it. New matrix entry `fp-contract` and a section in the traps guide, both with a probe; the skill says to pass the flag to your own `mojo run`. |
| **Tuples of mixed results.** bridge converted `Tuple[T, ...]` only of `Int`, `Float64`, `Bool`, `String`; a Mojo `Tuple` does not convert to a Python tuple, and `Python.tuple(...)` is an undeclared call. | Fixed: `Tuple[..., PythonObject, ...]` is a bridge type now, so a result that is sometimes the caller's int comes back as it was. |
| **`std.math` has no `fmod`** in Mojo 1.2, and `Int(py=...)` truncates a float instead of refusing it. | Written around in the port (an exact `x - trunc(x)`, and `bit_length`). |
| **`analyze` flags `/` as `int-division` everywhere**, also in code that only divides floats. | Known limit (docs/analyze.md: the scan reads code, not types). |
| **Tiny functions do not gain**, and only bench said so, at the end. | Issue #46: analyze now warns before porting (PR #47). |
| **A Python exception raised inside the port's `PythonObject` code loses its class** (`PortError`). | Issue #48. |

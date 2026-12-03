# `bench`

Says whether the port is actually faster, as its callers call it: through the shim, bridge
included.

```sh
pixi run python -m mojo_anything.bench recordings/unit ports/unit --target path/to/unit.py
pixi run python -m mojo_anything.bench REC_DIR PORT_DIR --target unit.py --json --out bench.json
```

Exit code: `0` it ran (whatever the verdicts: a slower port is still a correct one), `2` it could
not run. bench is not part of `gate`.

## What it times

- **Only functions that pass `diff`.** bench runs `diff` first (with its checks: the recording
  verifies, the build is current) and leaves out any function with a difference, saying so.
- **The recorded calls** of each function that returned or raised (not timeouts or crashes), as
  the recording mixes them: the numbers are per call, averaged over that mix.
- **Each side in its own process**, the port isolated as for `diff`, both **pinned to the same
  single CPU** (the last one allowed: the first usually handles most interrupts): neither can use more cores than the other (rust-anything withdrew speedups that
  compared four cores with a serial loop). Where pinning is not possible, the first line says so,
  and a port that ran more threads than the original is flagged.
- **The port through its shim:** checking the arguments, converting them to Mojo and back, and
  writing back the lists it changes are part of the cost, as they are for a caller.
- Arguments are prepared before the clock starts. A function the recording shows changing its
  arguments gets fresh ones for every call; the others reuse the same ones. Output goes to
  /dev/null and the garbage collector is off while a sample runs, on both sides.

## The numbers

Each side is first calibrated: how many passes over the function's calls make one sample last
`--min-time` seconds (default 0.05). Then `--samples` samples (default 7) are taken **in pairs**,
one of the original, then one of the port, so a change in the machine's load hits both halves of
a pair. The speedup is the median of the pairs' ratios (original's time over port's); the margin
is twice their median distance from it, relative, and never under 10%. The times printed per
call are each side's median sample.

| Verdict | When |
| --- | --- |
| `faster` | speedup at least 1 + margin |
| `slower` | speedup at most 1 / (1 + margin) |
| `same` | within the margin |

```
bench: 5 functions timed: 1 faster, 0 same, 4 slower (both sides pinned to CPU 11)

  scale     slower    0.08x  original 208 ns, port 2.55 µs per call  (margin 10%, 2 recorded calls)
            the original takes 208 ns per call, less than crossing the bridge costs: port it together with its caller, or pass the work in batches
  ...
  greet     faster    1.51x  original 1.69 µs, port 1.12 µs per call  (margin 10%, 2 recorded calls)
```

When a function is slower and the original takes under 2 µs per call, the time goes into
crossing the bridge rather than into the work: bench says so, and suggests porting the function
together with its caller (so the loop runs in Mojo) or passing the work in batches.

## Calls back into Python

For a port that calls back into Python (`python_calls` in `build.json`, DECISIONS.md S3), bench
also measures the share of the port's time spent running Python functions it called: frames the
port's Mojo code entered, timed with `sys.monitoring` in a separate pass. Built-in functions
called from Mojo run no Python frame and are not seen, so the share is a lower bound. The
harness's own helpers are not counted.

## Output

`--json` prints `cpu`, `samples`, `min_time`, `isolated`, `python_calls`, `run` (a nonce and the
hashes of the cases and the extension), `functions` (verdict, speedup, both median times,
margin, the raw paired samples, Python share, threads, note) and `not_benched`. `--out FILE` also writes
it: the file is removed when bench starts and written only when it finishes, so an old result is
never read as a new one.

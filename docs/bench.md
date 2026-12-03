# `bench`

Says whether the port is actually faster, as its callers call it: through the shim, bridge
included.

```sh
pixi run python -m mojo_anything.bench recordings/unit ports/unit --target path/to/unit.py
pixi run python -m mojo_anything.bench REC_DIR PORT_DIR --target unit.py --json --out bench.json
```

Exit code: `0` it ran (whatever the verdicts: a slower port is still a correct one), `2` it could
not run, or could time no function (a check that cannot run fails, DECISIONS.md V4). bench is not part of `gate`.

## What it times

- **Only functions that pass `diff`.** bench runs `diff` first (with its checks: the recording
  verifies, the build is current) and leaves out any function with a difference, or with one
  a known difference accepted, saying so.
- **The recorded calls** of each function that returned or raised (not timeouts or crashes), as
  the recording mixes them: the numbers are per call, averaged over that mix.
- **Each side in its own process**, the port isolated as for `diff`, both **pinned to the same
  single CPU**: neither can use more cores than the other (rust-anything withdrew speedups that
  compared four cores with a serial loop). The processes are started already pinned, so every
  thread they make inherits it, the Mojo runtime's thread pool included, and bench checks every
  thread's mask while it times. The CPU is on the most idle core (its hyper-threads counted)
  among those allowed, the fastest kind where cores differ (performance and efficiency cores),
  and the last such CPU (the first usually handles most interrupts). Where pinning cannot be done, or a thread escaped
  it, the first line says so.
- **The port through its shim:** checking the arguments, converting them to Mojo and back, and
  writing back the lists it changes are part of the cost, as they are for a caller.
- Arguments are prepared before the clock starts. A function the recording shows changing its
  arguments gets fresh ones for every call, prepared in chunks of at most 64 MiB pickled (more in memory); the others
  reuse the same ones. Output goes to /dev/null and the garbage collector is off while a sample
  runs, on both sides.

## The numbers

bench runs **five rounds**, each in a fresh pair of processes. In the first, each side is
calibrated: how many passes over the function's calls make one sample last `--min-time` seconds
(default 0.05). Each round then takes `--samples` sample pairs (default 3), one of each side,
alternating which goes first, so a change in the machine's load hits both halves of a pair. A
pair where either process spent more than 10% of the time ready to run but waiting for its CPU
behind something else (`/proc/self/task/*/schedstat`: a function that sleeps or blocks on
purpose does not count; where the kernel keeps no such statistics, the first line says a busy
machine is not detected), or while the CPU's hyper-thread siblings were busy more than half the time (they share
its core, and slow it), is left out and counted on the first line; a function with fewer than three undisturbed
pairs is not timed, and bench fails if no function could be.

Calibration stops growing a sample when preparing its fresh arguments would take over two
seconds; the samples are then shorter than `--min-time`, and the function's line says so.

The speedup is the median of all the pairs' ratios (original's time over port's). The margin
adds what varies within the rounds (twice the ratios' median distance from it) and between them
(their medians, from lowest to highest: what changes from one pair of processes to the next),
relative, and is never under 10%. The times printed per call are each side's median sample.

| Verdict | When |
| --- | --- |
| `faster` | speedup at least 1 + margin |
| `slower` | speedup at most 1 / (1 + margin) |
| `same` | within the margin |

```
bench: 5 functions timed: 1 faster, 0 same, 4 slower (both sides pinned to CPU 11, every thread)

  scale     slower    0.08x  original 227 ns, port 2.8 µs per call  (margin 25%, 2 recorded calls)
            the original takes 227 ns per call, less than crossing the bridge costs: port it together with its caller, or pass the work in batches
  ...
  greet     faster    1.46x  original 1.78 µs, port 1.19 µs per call  (margin 12%, 2 recorded calls)
```

When a function is slower and the original takes under 2 µs per call, the time goes into
crossing the bridge rather than into the work: bench says so, and suggests porting the function
together with its caller (so the loop runs in Mojo) or passing the work in batches.

## Calls back into Python

For a port that calls back into Python (`python_calls` in `build.json`, DECISIONS.md S3), bench
also measures the share of the port's time spent running Python functions it called: frames the
port's Mojo code entered, timed with `sys.monitoring` in a separate pass. It is an estimate:
built-in functions called from Mojo run no Python frame and are not seen (so it can be low), and
the monitoring's own cost inside those frames counts (so it can be high when the code called
back into makes many small calls). The harness's own helpers are not counted. The monitoring is
set up only in bench's port processes, never in diff's.

## What bench does not guard against

Changes in the machine from one run to the next that hit the two sides differently: a laptop
lowering its clock when it heats up, or system calls getting slower (a function that prints
pays one per call on both sides, the same extra cost on a smaller time). The rounds catch what
changes during a run, and widen the margin for it; between runs, compare numbers taken on a
quiet machine.

The numbers are not tamper-proof: the port runs in the same process as the code timing it, and
could detect being timed. bench is not part of `gate` and is not a check of correctness; a
port that cheats on time still has to pass `diff`. bench repeats the same recorded calls many
times, which favors anything that caches by argument (an original with `functools.lru_cache`, or
a port that remembers): the recorded mix of calls is what callers make, not how often they
repeat.

## Output

`--json` prints `cpu`, `samples`, `min_time`, `isolated`, `python_calls`, `run` (a nonce and the
hashes of the cases and the extension), `rounds`, `unpinned`, `disturbed`, `functions` (verdict, speedup, both median times,
margin, the raw paired samples, Python share, threads, note) and `not_benched`. `--out FILE` also writes
it: the file is removed when bench starts and written only when it finishes, so an old result is
never read as a new one.

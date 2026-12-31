# `bench`

Says whether the port is actually faster as its callers call it: through the shim, bridge
included.

```sh
pixi run python -m mojo_anything.bench recordings/unit ports/unit --target path/to/unit.py
pixi run python -m mojo_anything.bench REC_DIR PORT_DIR --target unit.py --json --out bench.json
```

Exit code: `0` it ran (whatever the verdicts: a slower port is still correct), `2` it could not
run or could time no function (a check that cannot run fails, DECISIONS.md V4). bench is not part
of `gate`.

## What it times

- **Only functions that pass `diff`.** bench runs `diff` first (with its checks: the recording
  verifies, the build is current) and leaves out, saying so, any function with a difference,
  accepted known differences included.
- **The recorded calls** of each function that returned or raised (not timeouts or crashes), in
  the recording's mix: numbers are per call, averaged over that mix. In a `recording@4`
  ([hierarchies.md](hierarchies.md), part 2) each call's nodes are rebuilt before the clock starts, and dropped from the port's arena
  after each chunk of calls, as the original frees its instances.
- **Each side in its own process**, the port isolated as for `diff`, both **pinned to the same
  single CPU**, so neither uses more cores than the other (rust-anything withdrew speedups that
  compared four cores with a serial loop). The processes start already pinned, so every thread
  they make inherits it, the Mojo runtime's thread pool included; bench checks every thread's
  mask while it times. The CPU is on the most idle core (hyper-threads counted) among those
  allowed, of the fastest kind where cores differ (performance and efficiency cores), and the
  last such CPU (the first usually handles most interrupts). If pinning cannot be done, or a
  thread escaped it, the first line says so.
- **The port through its shim:** checking arguments, converting them to Mojo and back, and
  writing back the lists it changes cost the caller, so they count.
- **Constructors and methods of a ported class** (docs/classes.md), as `Class.method`, the way
  diff replays them: each recorded call of a method runs on an instance built from the state the
  recording holds for it, on each side (the original's rebuilt without `__init__`, the port's
  with its shim's `_from_state`), a fresh one for every call, built before the clock starts. So
  the time is the call's, not that of building the instance or converting its fields; a
  constructor's time is building one through the shim, from its arguments. Instances given as
  arguments are built the same way.
- Arguments are prepared before the clock starts. A function the recording shows changing its
  arguments gets fresh ones per call, and a method a fresh instance, prepared in chunks of about
  64 MiB in memory (twice a pass's Python objects, measured with `tracemalloc`, for the copy a
  port's instance holds in Mojo; never less than pickled) and at most 65,536 calls; what the
  calls themselves keep in their instances comes on top, until the chunk is done. Others reuse
  the same ones. On both sides, output goes to /dev/null and the garbage
  collector is off while a sample runs.

## The numbers

bench runs **five rounds**, each in a fresh pair of processes. In the first, each side is
calibrated: how many passes over the function's calls make a sample last `--min-time` seconds
(default 0.05). Each round takes `--samples` sample pairs (default 3), one per side, alternating
which goes first, so a change in machine load hits both halves of a pair.

A pair is left out, and counted on the first line, when:

- either process spent over 10% of the time ready to run but waiting for its CPU behind
  something else (`/proc/self/task/*/schedstat`; a function that sleeps or blocks on purpose
  does not count; where the kernel keeps no such statistics, the first line says a busy machine
  is not detected), or
- the CPU's hyper-thread siblings were busy more than half the time (they share its core and
  slow it).

A function with fewer than three undisturbed pairs is not timed; bench fails if no function
could be.

Calibration stops growing a sample when preparing its fresh arguments would take over two
seconds; the samples are then shorter than `--min-time`, and the function's line says so.

The speedup is the median of all pairs' ratios (original's time over port's). The margin adds,
relative, what varies within rounds (twice the ratios' median distance from it) and between them
(round medians, lowest to highest: what changes from one pair of processes to the next), and is
never under 10%. Times per call are each side's median sample.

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
crossing the bridge, not the work: bench says so and suggests porting it with its caller (so the
loop runs in Mojo) or passing the work in batches.

## Calls back into Python

For a port that calls back into Python (`python_calls` in `build.json`, DECISIONS.md S3), bench
also estimates the share of the port's time spent in Python functions it called: frames its Mojo
code entered, timed with `sys.monitoring` in a separate pass. It can be low (built-in functions
called from Mojo run no Python frame, so are not seen) or high (monitoring's own cost inside
those frames counts, which matters when that code makes many small calls). The harness's own
helpers are not counted, except `python_call` (docs/bridge.md): a call through it counts whole,
built-in functions included. Monitoring is set up only in bench's port processes, never in diff's.

## What bench does not guard against

Changes in the machine between runs that hit the sides differently: a laptop lowering its clock
as it heats up, or system calls getting slower (a function that prints pays one per call on both
sides, the same extra cost on a smaller time). The rounds catch changes during a run and widen
the margin for them; between runs, compare numbers taken on a quiet machine.

The numbers are not tamper-proof: the port runs in the process timing it and could detect being
timed. bench is not part of `gate` nor a correctness check; a port that cheats on time still has
to pass `diff`. Repeating the same recorded calls many times favors anything that caches by
argument (an original with `functools.lru_cache`, or a port that remembers): the recorded mix is
what callers make, not how often they repeat it.

## Output

`--json` prints `cpu`, `samples`, `min_time`, `isolated`, `python_calls`, `run` (a nonce and the
hashes of the cases and the extension), `rounds`, `unpinned`, `disturbed`, `functions` (verdict,
speedup, both median times, margin, raw paired samples, Python share, threads, note) and
`not_benched`. `--out FILE` also writes it: the file is removed when bench starts and written
only when it finishes, so an old result is never read as a new one.

## C units (#21)

```sh
pixi run python -m mojo_anything.bench REC_DIR PORT_DIR --target path/to/unit.c
```

A recording made with another compiler version or `-O` level is stale for bench, as for gate:
diff alone takes it ([diff.md](diff.md#c-units-19), #152). bench times the original built here,
so the recording it is checked against must be of the same build.

For a C unit's recording, bench links both libraries into one C program rather than calling them
through `ctypes`, whose cost per call (microseconds) would hide calls of a few nanoseconds:

- **What it times**, as for a Python unit: diff runs first, and only the functions that pass it,
  over their recorded calls that returned (not crashes or timeouts), in the recording's mix.
- **The two sides.** The original is compiled as `record` compiled it (`CC` and `CFLAGS`, `-O2`
  by default; the first line names them), the port as `diff` builds it (`mojo build --emit
  shared-lib`; bench refuses to go on if that build is not the library diff just checked). A
  generated C program (`c_bench.py`, compiled with `-O2`) opens both with `dlopen`, each
  `RTLD_LOCAL` (the same names, kept apart), and calls each function through a function pointer
  from each: neither side can be inlined into the loop, and both pay the same indirect call.
- **The arguments** are in static tables built before the clock starts (floats from their exact
  bits). A buffer the function may change gets its recorded content copied back before each call,
  and an out-cell its recorded value, on both sides alike; the result is stored to a `volatile`.
  That costs a nanosecond or two per call on each side, which pulls the speedup of the cheapest
  functions toward 1.
- **Checked before it is timed.** The program first calls every recorded call once on each side
  and bench compares what each returned and changed with the recording: a difference (an argument
  passed wrongly, a port that is not the one diff checked) stops bench.
- **The numbers.** Each sample pair is a fresh process, pinned to the CPU chosen as for a Python
  unit before it loads either library, so a thread the port's runtime starts is pinned too (the
  program checks every thread's mask; a refused pin is reported, as unpinned). After one untimed
  pass per side it times one sample per side, alternating which goes first; five rounds of
  `--samples` pairs, the passes per sample calibrated first (at most 2^26 passes: a sample that is
  still shorter than `--min-time` is noted), and the same summary, margin and verdicts as above.
  A pair is left out when the process's threads waited for their CPU more than 10% of a sample, or
  the core's other hyper-threads were busy over half the time the process ran (its start-up and
  loading included).
- **Isolated** as diff isolates the port (unless `--no-isolation`): each run may read nothing
  diff denies the port and write only its scratch folder (which holds the original's library and
  the program, recorded arguments included), and may execute only itself and its loader; before
  it opens a library it adds a Landlock layer that executes nothing at all, so the port cannot
  start a program, through the loader either.
- **Its numbers are not a check.** Both libraries share the one process, so a port could patch
  the original or forge the report (bench refuses samples that claim more time than the process
  ran, no more). What the port returns is checked by diff, isolated, and by the check above; the
  timings are the port's to report.

There is no bridge to cross: the note about cheap functions dominated by the bridge does not
apply, and `python_share` is empty.

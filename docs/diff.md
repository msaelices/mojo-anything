# `diff`

Replays every recorded case against the built port and says exactly where it behaves
differently from the original.

```sh
pixi run python -m mojo_anything.diff recordings/unit ports/unit --target path/to/unit.py
pixi run python -m mojo_anything.diff REC_DIR PORT_DIR --target unit.py --json   # for agents
```

Keep the recording, the port and the original in separate folders. diff refuses a recording
inside the port folder (`bridge build` hashes everything there, and the port must not read the
recording) and an original inside the port folder. The port folder may sit inside the
original's folder.

Exit code: `0` every case matches (or is an accepted known difference), `1` some differ, `2`
diff could not run and there is no verdict.

## Before anything runs

A check that cannot run fails (DECISIONS.md V4). `diff` refuses to compare when:

- the recording does not verify: missing files, edited or truncated cases, a changed setting
  ([cases-schema.md](cases-schema.md#reading-a-recording));
- the recording is of another unit than `--target`, or is **stale**: a file of the original, a
  helper it imports (also lazily, inside a call), a data file it read, or the Python version,
  platform, time zone or locale changed since recording. A recorded file that cannot be found to
  check it counts as changed. Record the unit again;
- the port folder is not what the last `bridge build` made (`bridge.check`, with the target:
  [bridge.md](bridge.md#trusting-a-built-folder)), so a port older than its sources is never
  compared;
- `known-diffs.jsonl` has a malformed line.

These checks are in `mojo_anything/verify.py` (`verify`), which `fuzz`, `bench` and `gate` will
run too.

## Where the port runs

In its own process, one case at a time, with the recording's per-call timeout (`--timeout` to
change it, which is then printed on the first line). A crash or timeout ends that process; the
next case gets a fresh one. Output is captured from file descriptor 1, so Mojo's `print` is
compared as well as Python's; output that is not UTF-8 is a difference.

A port that calls the original instead of porting it would match every case. Three layers stop
it, none enough alone:

1. **The guard in the port's process** (`_port_worker.py`). The original's module name cannot
   be imported (also through `Python.import_module`). Its file, its cached bytecode, any Python
   source, bytecode or extension in its folder (all of a package unit, wherever it is) and any
   file in the recording's folder cannot be opened. Linking files, renaming the original's
   files, starting processes, loading libraries with ctypes and walking the garbage collector's
   objects are refused. The guard's state lives only in its audit hook's closure. A case where
   the port tried any of these is reported as **reached the original**: it never matches and is
   never accepted as a known difference, whatever the port returned. diff refuses to run when
   its own process already imported the unit (a unit named like a module the harness uses).
   Data files next to the original stay readable.
2. **`build.json`'s `python_calls`**, recomputed by `bridge check`: every direct use of Python in
   the port's own Mojo code, including attribute walks from a value to the interpreter's
   internals (`.__class__`, `.__subclasses__`, `.__globals__`, ...). diff prints how many on
   the first line and lists them; `gate` refuses the ones not declared (DECISIONS.md S3).
3. **`gate`'s held-out inputs** (#11): a port that memorized the recording fails on inputs it
   has never seen.

The guard is best-effort, not a sandbox: it runs inside the port's own interpreter and sees
only what Python sees. Native code is outside it: a port can read the original's file with
Mojo's own `open` and run it through Python. Running Python needs a call the second layer
lists, so the verdict says so on its first line. OS-level isolation (Landlock, a mount
namespace) is tracked in #33.

## What matches

A case matches when everything the recording holds agrees:

| Channel | Rule |
| --- | --- |
| outcome | Return, exception, timeout: the same kind. |
| `ok` | Same type and value: `True`, `1` and `1.0` differ, as do a tuple and a list, and `-0.0` and `0.0`. NaN matches NaN. Ints and strings are always exact. |
| `err` | Same exception type. The message only if the recording was made with `--messages`. |
| `stdout` | Exactly the same text. |
| `args_after`, `kwargs_after` | The arguments after the call, compared like `ok`: a port that does not change a list the original changes differs here. |

Never a match, whatever the recording says:

- a crash or timeout of the port, against a recorded return or exception (a recorded timeout
  matches only a port timeout);
- `PortCannotTake`, an argument the port's Mojo types cannot hold (such as an int beyond 64
  bits for an `Int`), even against a recorded `TypeError`;
- `PortError`, an error the port raised that names no Python exception;
- a port that reached the original.

A recorded crash of the original is undefined behavior: those cases are counted apart and never
make a port look more correct than it is.

**Float tolerance** is a setting of the recording, chosen by the user at record time
(`record --float-tolerance`, above 1e-6 only with `--allow-large-tolerance`). It is relative
(`|a - b| <= tol * max(|a|, |b|)`), applies to floats only (anywhere in values and arguments)
and is printed on the verdict's first line. NaN and the infinities stay exact; `-0.0` and `0.0`
match under a tolerance. To loosen it,
record again: a recording's settings cannot be changed afterwards.

## The verdict

```
diff: 6/12 cases match; 6 differ in 5 groups (exception messages not compared)

greet: stdout: 2 cases
  greet('ada')
    stdout, character 0: 'hello ada\n' expected, got ''
  ...

add: ok: 1 case
  add(20, 5)
    ok: 25 expected, got 26
```

The first line holds the count and **every loosening**: accepted known differences, a float
tolerance, messages not compared, a per-call timeout other than the recording's, and direct
calls into Python in the port. Then the differences, grouped by function and channel,
largest group first. Each group shows up to three distinct calls, with where the first
difference is: the channel, the path into the value (`args_after[0][2]`, `ok.key`) and, for
text, the character.

`--json` prints the same as data: `verdict` (`pass`, `fail`), `total`, `matched`, `accepted`,
`differ`, `undefined`, the recording's `settings`, `timeout` (when overridden), `python_calls`,
`run` (a nonce for this run, and the hashes of the recorded cases and of the extension compared,
so a result file can be tied to what produced it), `groups` (with `fn`, `channel`, `count`,
`examples`), `known_diffs` (each with how many cases it accepted) and `warnings`. If diff cannot
run it prints `{"verdict": "error", "error": ...}`. `--out FILE` also writes the JSON there: the
file is removed when diff starts and written only when it finishes, so an old result is never
read as a new one. Every case is compared exactly once and the totals must add up, or diff fails.

## Known differences

`known-diffs.jsonl`, in the recording's folder (or `--known-diffs PATH`), lists the differences
the user accepted. Each line needs a `reason`:

```json
{"fn": "add", "args": [20, 5], "kwargs": {}, "reason": "the original's off-by-one is fixed in #42"}
{"fn": "add", "condition": "int-beyond-i64", "reason": "callers never pass ints beyond 64 bits"}
```

- A case line accepts any difference of that one call (`args` and `kwargs` encoded as in
  `cases.jsonl`).
- `int-beyond-i64` accepts, for every case of the function whose arguments hold an int beyond
  64 bits, only the bridge refusing that int (`PortCannotTake ... (int-beyond-i64)`). A wrong
  result for such a call is still a difference. An int beyond 64 bits *returned* by the original
  is not covered: that is an overflow in the port.
- A case where the port reached the original, returned a value diff cannot read, or whose
  function the port lacks, is never accepted.
- Accepted cases are counted apart from matches and named on the first line; they are never
  printed as matches.
- They are capped at 10% of the compared cases: above that, diff fails rather than passing a
  port that does not do what the original does.
- A line that accepts nothing is reported, so the file does not keep stale entries.

## Limits

- The guard is best-effort; see [Where the port runs](#where-the-port-runs).
- The original's output is recorded from `sys.stdout`; an original that writes to file
  descriptor 1 directly (`os.write(1, ...)`) records nothing there, and a faithful port then
  shows a stdout difference.
- Every case pays one round trip to the port's process; a timeout costs the full timeout.

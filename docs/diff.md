# `diff`

Replays every recorded case against the built port and says exactly where it behaves
differently from the original.

```sh
pixi run python -m mojo_anything.diff ports/unit/rec ports/unit --target path/to/unit.py
pixi run python -m mojo_anything.diff REC_DIR PORT_DIR --target unit.py --json   # for agents
```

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
change it). A crash or timeout ends that process; the next case gets a fresh one.

The original cannot be reached from that process. Its module name cannot be imported (also by
the port's `Python.import_module`). Its file, and any Python source, bytecode or extension in its
folder, cannot be opened, the port's own folder, mojo-anything and the Python installation
excepted. A port that tries either way gets an error, and the case is reported as **reached the
original**: it never matches, whatever the port returned. Data files next to the original stay
readable. `build.json` lists every direct call into Python; `diff` warns about them, and `gate`
refuses the ones that are not declared.

Output is captured from file descriptor 1, so Mojo's `print` is compared as well as Python's.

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
and is printed on the verdict's first line. NaN and the infinities stay exact. To loosen it,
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
tolerance, messages not compared. Then the differences, grouped by function and channel,
largest group first. Each group shows up to three distinct calls, with where the first
difference is: the channel, the path into the value (`args_after[0][2]`, `ok.key`) and, for
text, the character.

`--json` prints the same as data: `verdict` (`pass`, `fail`), `total`, `matched`, `accepted`,
`differ`, `undefined`, the recording's `settings`, `groups` (with `fn`, `channel`, `count`,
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
- Accepted cases are counted apart from matches and named on the first line; they are never
  printed as matches.
- They are capped at 10% of the compared cases: above that, diff fails rather than passing a
  port that does not do what the original does.
- A line that accepts nothing is reported, so the file does not keep stale entries.

## Limits

- The guard against reaching the original works at the Python level: imports and file opens.
  Native code that reads the original's file through its own system calls is not seen;
  `build.json` lists the port's `external_call` and `DLHandle` uses, which `gate` refuses unless
  declared.
- Every case pays one round trip to the port's process; a timeout costs the full timeout.

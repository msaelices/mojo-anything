# `diff`

Replays every recorded case against the built port and says exactly where it behaves differently
from the original.

```sh
pixi run python -m mojo_anything.diff recordings/unit ports/unit --target path/to/unit.py
pixi run python -m mojo_anything.diff REC_DIR PORT_DIR --target unit.py --json   # for agents
```

Keep the recording, the port and the original in separate folders. diff refuses a recording inside
the port folder (`bridge build` hashes everything there, and the port must not read the recording)
and an original inside the port folder. The port folder may sit inside the original's folder.

Exit code: `0` every case matches (or is an accepted known difference), `1` some differ, `2` diff
could not run and there is no verdict.

## Before anything runs

A check that cannot run fails (DECISIONS.md V4). `diff` refuses to compare when:

- the recording does not verify: missing files, edited or truncated cases, a changed setting
  ([cases-schema.md](cases-schema.md#reading-a-recording));
- the recording is of another unit than `--target`, or is **stale**: a file of the original, a
  helper it imports (also lazily, inside a call), a data file it read, or the Python version or
  platform changed since recording. A recorded file that cannot be found counts as changed.
  Record the unit again. A different **time zone or locale** alone does not make it stale: the original
  runs again here on every recorded call, and the recording is trusted only if every outcome is
  the same (the first line then says "recorded elsewhere (...)"); otherwise it is stale (#78);
- the port folder is not what the last `bridge build` made (`bridge.check`, with the target:
  [bridge.md](bridge.md#trusting-a-built-folder)), so a port older than its sources is never
  compared;
- `known-diffs.jsonl` has a malformed line.

A `recording@4` (classes whose fields hold instances, [hierarchies.md](hierarchies.md), part 2)
is compared numbered: each case's sharing is the port's input, and its outcome is compared node
for node.

These checks are `verify` in `mojo_anything/verify.py`, which `fuzz`, `bench` and `gate` will run
too.

## Where the port runs

In its own process, one case at a time, with the recording's per-call timeout (`--timeout` changes
it, and is then printed on the first line). A crash or timeout ends that process; the next case gets
a fresh one. Output is captured from file descriptor 1, so Mojo's `print` is compared as well as
Python's; output that is not UTF-8 is a difference.

A port that calls the original instead of porting it would match every case. Three layers stop it:

1. **OS isolation** (`mojo_anything/isolate.py`, Linux Landlock), for the port's process and
   anything it runs, native code included. It cannot read the original's code: its file, the code
   files next to it that the recording fingerprinted (its helpers), all of a package unit, their
   cached bytecode, the version-control folders above it (`.git` holds copies), and the
   recording's folder. It cannot start any program (no second interpreter, no `git show`), write
   outside a private temporary folder (`TMPDIR` points there; `/dev/null` too), open TCP
   connections, signal outside processes, or create any socket (a seccomp filter: a Unix socket
   could reach a desktop service, such as the session bus, that starts programs for it).
   Everything else stays readable, data files next to the original included. This is the barrier:
   it does not depend on what the port's code looks like. Without Landlock (macOS, old kernels),
   diff fails unless run with `--no-isolation`, which the verdict's first line then states;
   isolation on macOS is future work.
2. **Hooks in the port's interpreter** (`_port_worker.py`), for clear reports. The original's module
   name cannot be imported; opening the files above, linking files, starting processes, ctypes,
   garbage-collector walks and tracing are refused. A case where the port tried one is reported as
   **reached the original**: never a match, never accepted as a known difference, whatever it
   returned. The hooks run inside the port's own interpreter and can be worked around, hence layer
   1; then the read fails at the OS level and the case is a plain difference. diff refuses to run
   when its own process already imported the unit (a unit named like a module the harness uses).
3. **`build.json`'s `python_calls`**, recomputed by `bridge check`: every direct use of Python in
   the port's own Mojo code, including any dunder attribute (`.__class__`, `.__getattr__`, ...),
   and every way out to native code (`external_call`, `DLHandle`, `std.ffi`, `std.subprocess`,
   `popen`, `fork`, `exec*`, `system`). diff prints the count on the first line and lists them;
   `gate` refuses the undeclared ones (DECISIONS.md S3). `gate`'s held-out inputs
   ([gate.md](gate.md)) then catch a port that memorized the recording.

Only the port's answers cross from its process to diff, which runs outside the sandbox: JSON, read
as data and checked against the shape the harness writes, never unpickled. An answer of another
shape, to another call, or a second answer to a call is reported as **wrote to diff's channel**
(never a match, never accepted) and the port's process is replaced.

Not covered by isolation: copies of the original's code outside its folder and history (an agent
can copy it into the port folder before `bridge build`, or anywhere else), and modules the original
imports from outside its folder, which are dependencies a port may also call. Running such a copy
needs Python or a way out to native code, which layer 3 lists; `bridge` refuses links in the port
folder, whose targets would be neither scanned nor hashed. Mojo packages installed in the
environment are not scanned: like the compiler, they are the environment's.

## What matches

A case matches when everything the recording holds agrees:

| Channel | Rule |
| --- | --- |
| outcome | Return, exception, timeout: the same kind. |
| `ok` | Same type and value: `True`, `1` and `1.0` differ, as do a tuple and a list, and `-0.0` and `0.0`. NaN matches NaN. Ints and strings are always exact. |
| `err` | Same exception type (its own group, `exception type`). The message only if recorded with `--messages`. |
| `stdout` | Exactly the same text. |
| `args_after`, `kwargs_after` | Compared like `ok`: a port that does not change a list the original changes differs here. |
| `self_after` | For a call on an instance ([classes.md](classes.md)): the instance's fields after the call, compared like `ok`. The port's instance is built from the recorded `self` with `_from_state`, never by replaying earlier calls, so each case stands alone. A method that returned `self` must return the same object (`{"$self": true}`): a copy differs. |

Never a match, whatever the recording says:

- a port crash or timeout against a recorded return or exception (a recorded timeout matches only a
  port timeout);
- `PortCannotTake`, an argument the port's Mojo types cannot hold (such as an int beyond 64 bits for
  an `Int`), even against a recorded `TypeError`;
- `PortError`, a port error naming no Python exception;
- a port that reached the original, or wrote to diff's channel anything but its answer.

A recorded crash of the original is undefined behavior: those cases are counted apart and never make
a port look more correct than it is.

**Float tolerance** is a recording setting the user chooses at record time (`record
--float-tolerance`, above 1e-6 only with `--allow-large-tolerance`). It is relative
(`|a - b| <= tol * max(|a|, |b|)`), applies to floats only (anywhere in values and arguments), and
is printed on the verdict's first line. NaN and the infinities stay exact; `-0.0` and `0.0` match
under a tolerance. To loosen it, record again: settings cannot be changed afterwards.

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
tolerance, messages not compared, a per-call timeout other than the recording's, and direct calls
into Python in the port. Then the differences, grouped by function and channel, largest group
first. Each group shows up to three distinct calls and where the first difference is: the channel,
the path into the value (`args_after[0][2]`, `ok.key`) and, for text, the character.

`--json` prints the same as data: `verdict` (`pass`, `fail`), `total`, `matched`, `accepted`,
`differ`, `undefined`, the recording's `settings`, `timeout` (when overridden), `isolated`,
`python_calls`, `run` (a nonce, and the hashes of the recorded cases and of the extension compared),
`groups` (with `fn`, `channel`, `count`, `examples`), `known_diffs` (each with how many cases it
accepted), `warnings` and `notes` (what the first line adds from the recording's check: a time
zone, locale, compiler version or `-O` level the original was run again for). If diff cannot run it prints `{"verdict": "error", "error": ...}`.
`--out FILE` also writes the JSON there; the file is removed when diff starts and written only when
it finishes, so an old result is never read as a new one. Every case is compared exactly once and
the totals must add up, or diff fails.

The nonce is random unless the caller passes `--nonce`. A random one only tells runs apart; a caller
that reads the result file (as `gate` will) passes its own and checks it comes back, so a file left
by another run, or written by hand, is not taken for its result.

## Known differences

`known-diffs.jsonl`, in the recording's folder (or `--known-diffs PATH`), lists the differences the
user accepted. Each line needs a `reason`:

```json
{"fn": "add", "args": [20, 5], "kwargs": {}, "reason": "the original's off-by-one is fixed in #42"}
{"fn": "add", "condition": "int-beyond-i64", "reason": "callers never pass ints beyond 64 bits"}
```

- A case line accepts any difference of that one call (`args` and `kwargs` encoded as in
  `cases.jsonl`).
- `int-beyond-i64` accepts, for every case of the function whose arguments hold an int beyond 64
  bits, only the bridge refusing that int (`PortCannotTake ... (int-beyond-i64)`). A wrong result
  for such a call is still a difference. An int beyond 64 bits *returned* by the original is not
  covered: that is an overflow in the port.
- Never accepted: a case where the port reached the original, returned a value diff cannot read, or
  lacks the function.
- Accepted cases are counted apart from matches, named on the first line, never printed as matches.
- They are capped at 10% of the compared cases: above that, diff fails rather than pass a port that
  does not do what the original does.
- A line that accepts nothing is reported, so the file keeps no stale entries.

## C units (#19)

```sh
pixi run python -m mojo_anything.diff REC_DIR PORT_DIR --target path/to/unit.c
```

For a recording of a C unit ([record.md](record.md#c-units-19)), the port folder holds a
`port.mojo` (and any `.mojo` files it imports, nothing else: a link or another file is refused;
the port cannot read the folder while it runs either, so nothing there is loaded in place of
porting) with one export per C function, of the same C
types:

```mojo
@export("adler32")
def adler32(data: ImmPointer[UInt8, ImmUnsafeUntrackedOrigin], n: UInt) abi("C") -> UInt32:
    ...
```

A byte buffer is an `ImmPointer[UInt8, ImmUnsafeUntrackedOrigin]` (`MutPointer[..., MutUnsafeUntrackedOrigin]`
when not `const`) and its `size_t` a `UInt`; a `const char *` an `ImmPointer[c_char, ...]`; an
out-pointer a `MutPointer` to its scalar; a struct a `TrivialRegisterPassable` struct of the same
fields. An example: `tests/fixtures/c_port/port.mojo`, a port of `tests/fixtures/c/checks.c`.
`bridge new unit.c` writes these exports as stubs ([bridge.md](bridge.md#c-units-18)).

- **The recording is checked first**: the same source (by name), every file the recording
  fingerprinted (the source and the headers of its own it includes) with the same hash and no new
  one included, and the same compiler, `CFLAGS`, words given in `CC` after the compiler
  (`cc_args`) and platform; else it is stale. A different **compiler version** (the same
  compiler's `--version` line but its numbers, a packager's version and the command's own name:
  gcc to clang stays hard) or **`-O` level** (`CFLAGS` whose words, as the shell splits them and
  in their order, differ in their `-O`, `-O0`..`-O3`, `-Os`, `-Oz`, `-Og` words only, not one
  given to another option such as `-Xclang -O3`; #152) alone does not make it stale: the
  original is built here and run again on every recorded call. If every outcome is the same,
  the port is judged against the recording and the verdict's first line names the facts that
  differ; otherwise the original itself behaves differently here (undefined or
  implementation-defined behaviour, or the compiler), diff lists the calls, and the verdict is
  "record again here", not a judgement of the port. Any other flag (`-ffast-math`, `-Ofast`, a
  `-D`), a flag given in `CC`, a fact missing from the recording, the platform and the locale
  stay hard. Only diff takes such a recording: gate, fuzz and bench want the recording's own
  machine. No `bridge build`
  is checked: diff builds `port.mojo` itself, every run, into a scratch folder (`mojo build
  --emit shared-lib`), so the verdict is always of the port as it is. Its warnings are listed.
- **The port runs where the original was recorded**: the same worker, a forked child per call,
  the locale C, with the recording's per-call timeout. The worker is isolated as a Python port's
  process is (Landlock, before the library loads): it cannot read the unit's source and headers,
  libraries and object files anywhere under the source's folder (`*.so`, `*.a`, `*.o`, or any file
  starting as an ELF, archive or Mach-O one does, whatever its name: a build of the original; the
  Python and Mojo installs excepted), the port folder, the version-control folders above it, or
  the recording, nor start a program. As for a Python unit, these follow `--target`: a build of
  the original kept elsewhere, or a copy of the source given as `--target`, is not denied.
- **What matches**: a return matches when its value, `errno` after the call (set to 0 before),
  what it printed on stdout and the buffers and out-cells after it all match; a timeout matches
  only a timeout. The port's buffers sit between inaccessible pages as the original's did: writing
  past one is a `SIGSEGV`, and writing just before one (or in an out-cell's alignment gap) changes the
  random bytes around it, the crash `wrote outside a buffer`; neither matches a return. `errno` is
  compared on every call that returned, set or not: a port that calls a libc function that fails
  (an `open` refused) leaves its `errno` as the original would not. A function `port.mojo` does
  not export differs on each of its cases ("not in the port"). Recorded crashes of the original
  are undefined behaviour, counted apart from N/N as for Python units (a function with only such
  cases that `port.mojo` does not export is warned about). A function counts as exported only when
  the port's library defines it: one of its dependencies' (libc's `abs`) does not.
  `python_calls` is empty: a C port calls native code through `external_call` as a matter of course.
- `fuzz` and `gate` check a C unit's port too ([fuzz.md](fuzz.md#c-units-19),
  [gate.md](gate.md#c-units-19)), and `bench` times one ([bench.md](bench.md#c-units-21)).

## Limits

- Without Landlock the port is guarded only inside its own interpreter; see
  [Where the port runs](#where-the-port-runs).
- The original's output is recorded from `sys.stdout`; an original that writes to file descriptor 1
  directly (`os.write(1, ...)`) records nothing there, and a faithful port then shows a stdout
  difference.
- Every case pays one round trip to the port's process; a timeout costs the full timeout.

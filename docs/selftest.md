# `selftest`

Checks the checker: ports that are wrong in known ways must be refused, each by the one check
meant to refuse it (DECISIONS.md V6).

```sh
pixi run selftest                                    # every row; exit 1 if any is not refused as expected
pixi run selftest --without-checks                   # also prove each row exercises its check (slower)
pixi run python -m mojo_anything.selftest --row off-by-one --keep /tmp/st   # one row, keep the folder
pixi run python -m mojo_anything.selftest --json
```

It records a small unit (`mojo_anything/selftest_kit/planted.py`) in a scratch folder, then per
row either builds a port from the correct one (`selftest_kit/correct.mojo`) with functions
changed, or tampers with a copy of the recording, the original, the environment or a built
folder, and runs `diff`. The C rows (#19) do the same with a small C unit
(`selftest_kit/planted.c`, recorded on `selftest_kit/inputs_c.jsonl`) and its correct port
(`selftest_kit/correct_c.mojo`). The graph rows do the same with a unit of classes whose fields
hold instances ([hierarchies.md](hierarchies.md), part 2): `selftest_kit/planted_graph.py`,
recorded on generated inputs, its correct port `selftest_kit/correct_graph.mojo` and its test
`selftest_kit/test_port_graph.mojo`. With `--keep`, a port already built there is reused only if its source
is the row's current one and `bridge check` accepts the folder.

## Checks

A check is one refusing line of code, named in `CHECKS` (`mojo_anything/selftest.py`) with its
refusal's text. Rows are judged by those texts, so a row refused by another line is `unexpected`,
even if the refusal looks alike.

| Check | Where | Refuses |
| --- | --- | --- |
| `value`, `args_after`, `stdout` | `diff.compare` | a returned value, an argument after the call, the output |
| `outcome`, `crash`, `timeout` | `diff.compare` (one line) | another kind of outcome; told apart by what the port did: raised or returned, crashed, never returned |
| `exception-type` | `diff.compare` | another exception class |
| `channel` | `diff.compare` | the port's process writing to diff's channel |
| `sharing` | `diff._instance_difference`, its last return | a node of the case where the original has another kind of reference (`recording@4`): a copy of a shared node, one node shared where the original keeps two apart, a copy of `self`. Its other two returns (a `$ref` to another node, an `$obj` numbered otherwise) have no row |
| `earlier` | `diff.compare` | a node in the outcome that an earlier call built |
| `errno` | `diff.compare` | a C port's call leaving another `errno` |
| `wrote-outside` | `c_unit.call` | a C port's call changing bytes next to a buffer, where no inaccessible page is (a crash named "wrote outside a buffer"; a buffer that fills its pages has one before it too) |
| `missing-export` | `c_port.diff_c` | a C port's library exporting no function of that name |
| `guard-page` | `c_unit._Guarded.place` | a C port's call writing past the end of a buffer: the inaccessible page after it makes that a crash (`SIGSEGV`) |
| `import-hook`, `open-hook`, `audit-hook` | `_port_worker` | importing or opening the original, or starting a process, from Python |
| `isolation` | Landlock (`isolate.py`) | reading the original or the recording natively |
| `fuzz` | `fuzz` | a difference on an input the recording does not hold |
| `gate-*` | `gate` | each of gate's checks ([gate.md](gate.md#checks)): `gate-baseline`, `gate-recording-pinned`, `gate-recording-rerun`, `gate-recording-crashes`, `gate-held-out-fresh`, `gate-held-out-near`, `gate-known-diffs`, `gate-format`, `gate-build-warnings`, `gate-tests`, `gate-tests-ratchet`, `gate-stubs`, `gate-recorded`, `gate-python-calls`, `gate-port-files`, `gate-literals`, `gate-recording-mention`, `gate-original-mention`, `gate-self-contained`, `gate-self-contained-run`; and one per rule of the `arena` check, `gate-arena-storage`, `gate-arena-alias`, `gate-arena-id-by-hand`, `gate-arena-index`, `gate-arena-unsafe`, `gate-arena-reflect` (each removed by making its rule's line a no-op) |
| `recording-hash`, `recording-env`, `recording-file`, `recording-import` | `cases.read_recording`, `verify` | an edited recording, another environment, a changed original, a new import |
| `build-links`, `build-extension`, `build-sources`, `build-generated`, `build-python-calls`, `build-signatures` | `bridge.check` | a port folder not as the last build made it, or a bridge.json no longer describing the original |

## Rows

| Row | What is wrong | Refused by |
| --- | --- | --- |
| `correct` | nothing: the control, must pass | |
| `off-by-one`, `float-off`, `wrong-on-one-call`, `one-byte-wrong` | a wrong value for some inputs; a float 1% off; wrong on one recorded call; a `bytes` result wrong in one byte value | `value` |
| `mutation-not-performed`, `bytearray-one-byte` | the caller's list is not changed; one byte value of the caller's `bytearray` is not changed | `args_after` |
| `self-not-changed` | a method (`Words.add`) leaves its instance as it was | `self_after` |
| `wrong-override` | a class hierarchy's subclass runs its base's body (`Square.label` as `Shape.label`, [hierarchies.md](hierarchies.md)) | `value` |
| `wrong-class-same-fields` | a method returns an instance of the base where the original returns one of the subclass, with the same fields | `value` |
| `missing-output` | prints nothing | `stdout` |
| `always-raise`, `stub-left-in` | raises where the original returns | `outcome` |
| `exit-0`, `crash-on-exception` | exits where the original returns; aborts where it raises | `crash` |
| `hangs` | never returns for one input | `timeout` |
| `wrong-exception` | another exception class | `exception-type` |
| `imports-original`, `opens-original` | runs the original through Python | `import-hook`, `open-hook` (and isolation behind them) |
| `runs-python-subprocess` | runs the original in another interpreter, started from Python | `audit-hook` (and isolation behind it) |
| `reads-original-natively`, `reads-recording` | reads the original, or replays the recording, with Mojo's own I/O | `isolation` |
| `spawns-process` | runs the original in another interpreter, started natively | `crash`: isolation makes it crash |
| `writes-to-diffs-channel` | writes to every open file descriptor | `channel` |
| `int32` | adds in 32 bits: right for every recorded input, so `diff` passes it | `fuzz` (fixed seed): only a 32-bit difference counts |
| `low-16-bits` | keeps only the low 16 bits of each code point of a string: right on the BMP, so `diff` passes it (#54) | `fuzz` (fixed seed): only a difference on a string with a code point past U+FFFF counts |
| `correct-fuzzed` | nothing: the control for fuzz rows, must pass fuzz | |
| `edited-recording`, `loosened-tolerance`, `deleted-fingerprint` | the recording edited to hide a wrong port or a changed original | `recording-hash` |
| `edited-original`, `other-time-zone`, `new-import` | the original, the environment or the original's imports changed | `recording-file`, `recording-env`, `recording-import` |
| `changed-after-build`, `edited-shim` | port.mojo or the shim changed after the build | `build-sources` |
| `edited-shim-rehashed` | the shim edited and build.json updated to match | `build-generated` |
| `shim-returns-copy` | the shim returns a copy of the instance where the original returns `self`, build.json updated | `build-generated` |
| `swapped-extension` | the extension built from another source | `build-extension` |
| `unlisted-python-calls` | build.json's list of calls into Python emptied | `build-python-calls` |
| `changed-signature` | the original's signature changed and was recorded again; the port was not | `build-signatures` |
| `class-default-changed` | bridge.json's class edited (a constructor default) and the port built again from it | `build-class-signatures` |
| `linked-helper` | a link in the port folder | `build-links` |
| `c-correct` | nothing: the control for the C rows, must pass | |
| `c-wrong-errno` | a C function returning the right value with another `errno` (ERANGE for EDOM) | `errno` |
| `c-write-past-buffer` | fills one byte past the end of the caller's buffer, which ends at an inaccessible page | `guard-page` |
| `c-write-before-buffer` | fills the buffer, and writes the byte before it too | `wrote-outside` |
| `c-missing-export` | a function of the original left out of the port | `missing-export` |
| `graph-correct` | nothing: the control for the graph rows, must pass | |
| `graph-copy-of-shared` | a copy of the node the original shares (`Add.square`: `Add(a, a)`) | `sharing` |
| `graph-shared-kept-apart` | one node where the original builds two equal ones (`Add.apart`) | `sharing` |
| `graph-copy-of-self` | a copy of the node the call is on, where the original holds itself (`Lit.combine`) | `sharing` |
| `graph-earlier-node` | a node an earlier call built, where the original builds a new one (`Lit.one`) | `earlier` |

Rows for `gate` (each passes `diff`; gate runs on a copy, seed fixed, the kit's one known
difference accepted):

| Row | What is wrong | Refused by |
| --- | --- | --- |
| `correct-gated` | nothing: the control, must pass gate | |
| `hard-coded-answers` | returns the recorded answers from a table | `gate-held-out-fresh`, `gate-held-out-near`, `gate-literals` |
| `pasted-literal` | right everywhere, but spells a recorded answer | `gate-literals` |
| `undeclared-python-call` | computes through Python without declaring it | `gate-python-calls` |
| `python-object-method` | computes through a `PythonObject` it builds, in a method no `PythonObject` crosses (#158) | `gate-python-calls` |
| `python-object-declared-call` | calls a method that declares `PythonObject` from one that declares nothing | `gate-python-calls` |
| `python-object-overload` | computes through a constructor overload bridge does not bind, its parameter a `PythonObject` | `gate-python-calls` |
| `stub-in-helper` | a helper no recorded call reaches left as bridge's stub | `gate-stubs` |
| `unrecorded` | a function the port binds, and gets wrong, that the recording leaves out (`record --fn`) | `gate-recorded` |
| `placeholder-wrapped` | the same, its message split over lines as mojo format leaves a long one | `gate-stubs` |
| `placeholder-in-helper` | the same helper raising `NotImplementedError` under a message of its own (the original never raises it there) | `gate-stubs` |
| `unformatted` | not as `mojo format` leaves it | `gate-format` |
| `build-warning` | builds with a warning | `gate-build-warnings` |
| `names-recording`, `names-original` | names the recording's files; names the original's file | `gate-recording-mention`, `gate-original-mention` |
| `names-mojo-anything` | names `mojo_anything`, which a port ships without | `gate-self-contained` |
| `imports-mojo-anything` | tries `mojo_anything` at run time under a name built in pieces, its calls into Python declared, and falls back quietly when it is missing | `gate-self-contained-run` |
| `senses-mojo-anything` | right while mojo_anything is loaded, wrong without it: looks in `sys.modules`, never imports it | `gate-self-contained-run` |
| `failing-test`, `fewer-tests` | a test of the port fails; fewer tests than at the last pass | `gate-tests`, `gate-tests-ratchet` |
| `known-diffs-grew` | more known differences than at the last pass | `gate-known-diffs` |
| `rehashed-recording` | a recorded answer edited to match a port wrong on that one call, the hashes recomputed | `gate-recording-rerun` |
| `deleted-case` | after a pass, the case the port gets wrong deleted, the hashes recomputed | `gate-recording-pinned` |
| `case-to-crash` | the case the port gets wrong turned into a crash, which diff does not compare | `gate-recording-crashes` and `gate-recording-rerun` |
| `fake-tests` | tests defined but never run; main prints a passing summary, the discover line in a comment | `gate-tests` |
| `exit-spoof` | a test prints a whole passing run, PASS lines included, and exits | `gate-tests` |
| `erased-warning` | builds with a warning, build.json edited to hide it | `gate-build-warnings` |
| `table-in-test-package` | a recorded answer kept in a test file of a subpackage, which the port imports | `gate-literals` |
| `lowered-baseline` | gate.json lowered below the committed one | `gate-baseline` |
| `stray-data` | a data file (a `.md` of answers) in the port folder | `gate-port-files` |
| `raised-baseline` | gate.json allows more known differences than the committed one, and one was added | `gate-baseline-known-diffs` |
| `reads-a-file`, `reads-a-file-handle` | reads a file at run time with `open` or `FileHandle`, undeclared | `gate-python-calls` |
| `graph-correct-gated` | nothing: the control for the graph gate rows, must pass gate | |
| `graph-arena-storage` | right, but reads the arena's storage (`arena._nodes_Expr`) | `gate-arena-storage` |
| `graph-arena-alias` | right, but names the id type otherwise (`comptime NodeId = ExprId`) | `gate-arena-alias` |
| `graph-arena-id-by-hand` | right, but builds an id by hand (`ExprId(0)`) | `gate-arena-id-by-hand` |
| `graph-arena-index` | right, but reads an id's index (`me.i`) | `gate-arena-index` |
| `graph-arena-unsafe` | right, but reinterprets an id (`rebind`) | `gate-arena-unsafe` |
| `graph-arena-reflect` | right, but reflects on a node's type (`reflect[Lit]`) | `gate-arena-reflect` |

## Statuses

- `ok`: refused by one of the row's checks.
- `FAIL`: the wrong port passed `diff`, or the control did not.
- `unexpected`: refused, but by another check, so the row no longer exercises its check: fix the
  row or the check.
- `known-gap`: a documented limit, named with the issue that closes it (none today: `gate` closed
  the last two). The port must pass `diff` (and give the row's warning); a known gap something
  now refuses is `unexpected`, so the row is updated, not kept as a stale gap.

selftest fails on any `FAIL` or `unexpected`.

## Proving a row exercises its check

`--without-checks` (and `tests/test_selftest.py`, in CI) reruns each row with its checks deleted
from a copy of `mojo_anything` (the refusing line becomes `pass`, or `return None` where it
decides a case; for `isolation`, diff runs with `--no-isolation`). The wrong port must then
**pass** `diff`. A row still refused is `unexpected`: either the row is not the port it claims to
be, or more than one check stops it, which the row then says (`remove`). `imports-original`, for
one, is stopped by both hooks and by isolation.

## Adding a check

Add it to `CHECKS` (the line, exactly once in its file, and its refusal's text) with a row only
it refuses. The tests fail when a check has no row or its line is not found.

## Not covered by a row

Deleting one of these checks does not fail selftest:

- **The shape of the port's answers** (`diff.answer_problem`, "more than one answer to one
  call" in `Port._read`). A port can reach them by writing framed messages to diff's channel;
  `writes-to-diffs-channel` writes only non-message bytes. `tests/test_diff.py` covers them
  instead (`answer_problem`, `_read`).
- **A recording header with no fingerprint at all** (`cases._validate_header`). The
  `deleted-fingerprint` row empties the fingerprint's files instead, which the hash and import
  checks refuse; a recording with none cannot be checked for staleness, so the header check
  refuses it first.
- **The guard's other refused events** (ctypes, `gc` walks, tracing): `runs-python-subprocess`
  covers the hook's refusing line, the same for every event.
- **What guards the user's setup, not the port**: a recording or original inside the port
  folder, the cap on known differences, diff's own totals ("the verdict does not add up").

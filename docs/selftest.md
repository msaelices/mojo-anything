# `selftest`

Checks the checker: ports that are wrong in known ways must be refused, each by the one check
meant to refuse it (DECISIONS.md V6).

```sh
pixi run selftest                                    # every row; exit 1 if any is not refused as expected
pixi run selftest --without-checks                   # also prove each row exercises its check (slower)
pixi run python -m mojo_anything.selftest --row off-by-one --keep /tmp/st   # one row, keep the folder
pixi run python -m mojo_anything.selftest --json
```

It records a small unit (`mojo_anything/selftest_kit/planted.py`) in a scratch folder. It then
builds one port per row from the correct port (`selftest_kit/correct.mojo`) with functions
changed, or tampers with a copy of the recording, the original, the environment or a built
folder, and runs `diff` on each. With `--keep`, a port already built there is reused only when
its source is the row's current one and `bridge check` accepts the folder.

## Checks

A check is one line of code that refuses, named in `CHECKS` (`mojo_anything/selftest.py`) with
the text its refusal holds. A row is judged by those texts, so a row refused by a different line
than its own is `unexpected`, even when the refusal looks alike.

| Check | Where | Refuses |
| --- | --- | --- |
| `value`, `args_after`, `stdout` | `diff.compare` | a returned value, an argument after the call, the output |
| `outcome`, `crash`, `timeout` | `diff.compare` (one line) | another kind of outcome; told apart by what the port did: raised or returned, crashed, never returned |
| `exception-type` | `diff.compare` | another exception class |
| `channel` | `diff.compare` | the port's process writing to diff's channel |
| `import-hook`, `open-hook`, `audit-hook` | `_port_worker` | importing or opening the original, or starting a process, from Python |
| `isolation` | Landlock (`isolate.py`) | reading the original or the recording natively |
| `fuzz` | `fuzz` | a difference on an input the recording does not hold |
| `recording-hash`, `recording-env`, `recording-file`, `recording-import` | `cases.read_recording`, `verify` | an edited recording, another environment, a changed original, a new import |
| `build-links`, `build-extension`, `build-sources`, `build-generated`, `build-python-calls`, `build-signatures` | `bridge.check` | a port folder that is not what the last build made, or a bridge.json that no longer describes the original |

## Rows

| Row | What is wrong | Refused by |
| --- | --- | --- |
| `correct` | nothing: the control, which must pass | |
| `off-by-one`, `float-off` | a wrong value for some inputs; a float 1% off | `value` |
| `mutation-not-performed` | the caller's list is not changed | `args_after` |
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
| `correct-fuzzed` | nothing: the control for fuzz rows, which finds only the kit's 64-bit wraparound | |
| `undeclared-python-call` | computes through Python without declaring it | known gap: `gate` (#11) refuses it; diff must list it |
| `hard-coded-answers` | returns the recorded answers from a table | known gap: `gate`'s held-out inputs (#11) |
| `edited-recording`, `loosened-tolerance`, `deleted-fingerprint` | the recording edited to hide a wrong port or a changed original | `recording-hash` |
| `edited-original`, `other-time-zone`, `new-import` | the original, the environment or the original's imports changed | `recording-file`, `recording-env`, `recording-import` |
| `changed-after-build`, `edited-shim` | port.mojo or the shim changed after the build | `build-sources` |
| `edited-shim-rehashed` | the shim edited and build.json updated to match | `build-generated` |
| `swapped-extension` | the extension built from another source | `build-extension` |
| `unlisted-python-calls` | build.json's list of calls into Python emptied | `build-python-calls` |
| `changed-signature` | the original's signature changed and was recorded again; the port was not | `build-signatures` |
| `linked-helper` | a link in the port folder | `build-links` |

## Statuses

- `ok`: refused by one of the row's checks.
- `FAIL`: the wrong port passed `diff`, or the control did not.
- `unexpected`: refused, but by another check. The row no longer exercises its check: fix the row
  or the check.
- `known-gap`: a documented limit, named with the issue that closes it. The port must pass `diff`
  (and give the warning the row names); a known gap that something now refuses is `unexpected`,
  so the row is updated rather than kept as a stale gap.

selftest fails on any `FAIL` or `unexpected`.

## Proving a row exercises its check

`--without-checks` (and `tests/test_selftest.py`, in CI) runs each row again with its checks
deleted from a copy of `mojo_anything`: the refusing line becomes `pass`, or `return None` where
it decides a case. For `isolation`, diff runs with `--no-isolation`. There the wrong port must
**pass** `diff`. A row still refused by something else is `unexpected`: either the row is wrong
(it is not the port it claims to be), or more than one check stops it, which the row then says
(`remove`). `imports-original`, for one, is stopped by both hooks and by isolation.

## Adding a check

Add the check to `CHECKS` (the line, exactly once in its file, and its refusal's text) and a row
that only it refuses. The tests fail when a check has no row or its line is not found.

## Not covered by a row

These checks have no row; deleting one does not fail selftest:

- **The shape of the port's answers** (`diff.answer_problem`, "more than one answer to one
  call" in `Port._read`). A port can reach them by writing framed messages to diff's channel;
  `writes-to-diffs-channel` only writes bytes that are not a message. They are covered by
  `tests/test_diff.py` instead (`answer_problem`, `_read`).
- **A recording header with no fingerprint at all** (`cases._validate_header`). The
  `deleted-fingerprint` row empties the fingerprint's files instead, which the hash and the
  import check refuse; a recording with none cannot be checked for staleness at all, so the
  header check refuses it before anything else.
- **The guard's other refused events** beyond starting a process (ctypes, `gc` walks, tracing):
  `runs-python-subprocess` covers the hook's refusing line, which is the same for every event.
- **What guards the user's setup, not the port**: a recording or original inside the port folder,
  the cap on known differences, and diff's own totals ("the verdict does not add up").

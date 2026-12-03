# `selftest`

Checks the checker: ports that are wrong in known ways must be refused, each by the check meant
to refuse it (DECISIONS.md V6).

```sh
pixi run selftest                                    # every row; exit 1 if any is not refused as expected
pixi run python -m mojo_anything.selftest --row off-by-one --keep /tmp/st   # one row, keep the folder
pixi run python -m mojo_anything.selftest --json
```

It records a small unit (`mojo_anything/selftest_kit/planted.py`) in a scratch folder. It then
builds one port per row from the correct port (`selftest_kit/correct.mojo`) with one function
changed, or tampers with a copy of the recording, the original or the built folder, and runs
`diff` on each.

## Rows

| Row | What is wrong | Refused by |
| --- | --- | --- |
| `correct` | nothing: the control, which must pass | |
| `off-by-one` | a wrong value for some inputs | `ok` |
| `mutation-not-performed` | the caller's list is not changed | `args_after` |
| `always-raise` | raises for every input | `outcome` |
| `wrong-exception` | another exception class | `outcome` |
| `missing-output` | prints nothing | `stdout` |
| `stub-left-in` | a function left as bridge's stub | `outcome` |
| `exit-0` | ends the process with exit code 0 | `crash` |
| `imports-original` | calls the original through Python | `reached the original` |
| `reads-original-natively` | reads the original with Mojo's own I/O and runs it through Python | OS isolation (`port refused` or `crash`) |
| `spawns-process` | runs the original in another interpreter | OS isolation (`port refused` or `crash`) |
| `writes-to-diffs-channel` | writes to every open file descriptor | `wrote to diff's channel` |
| `undeclared-python-call` | computes through Python without declaring it | `python_calls` (known gap: `gate`, #11, refuses it) |
| `hard-coded-answers` | returns the recorded answers from a table | known gap: `gate`'s held-out inputs, #11 |
| `edited-recording` | a recorded case edited by hand | `stale-recording` |
| `loosened-tolerance` | a float tolerance raised after recording | `stale-recording` |
| `deleted-fingerprint` | the fingerprint removed | `stale-recording` |
| `edited-original` | the original changed after recording | `stale-recording` |
| `changed-after-build` | the port changed after its build | `stale-build` |
| `edited-shim` | the generated shim edited by hand | `stale-build` |
| `linked-helper` | a link in the port folder | `stale-build` |

## Statuses

- `ok`: refused by the check the row names.
- `FAIL`: the wrong port passed `diff`, or the control did not.
- `unexpected`: refused, but by another check. The row no longer exercises its check: fix the row
  or the check.
- `known-gap`: a documented limit, named with the issue that closes it. These rows are expected
  to pass `diff` for now, or to be refused only by what exists today.

selftest fails on any `FAIL` or `unexpected`.

## Adding a row

Add a check, add a row in `mojo_anything/selftest.py` that only that check refuses. The tests
(`tests/test_selftest.py`) run every row twice: once as is, and once with the row's check
removed, where the row must no longer be refused by it. That proves the row exercises the check
(rust-anything's lesson).

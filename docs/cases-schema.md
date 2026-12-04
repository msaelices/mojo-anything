# Recording format

A recording is two files in the unit's directory, read and written by `mojo_anything/cases.py`:

- `cases.jsonl`: what the original did, one call per line.
- `recording.json`: the sidecar. It names the schema, fingerprints the original, keeps the
  settings the recording was made with, and holds the number of cases and their hash.

Schema id: `mojo-anything/recording@1`. A change to either file's shape bumps it.

## `cases.jsonl`

```json
{"fn": "rgb_to_hsv", "args": [0.2, 0.4, 0.4], "kwargs": {}, "ok": {"$tuple": [0.5, 0.5, 0.4]}, "stdout": "", "args_after": [0.2, 0.4, 0.4], "kwargs_after": {}, "src": "generated"}
{"fn": "parse", "args": [""], "kwargs": {"strict": true}, "err": {"type": "ValueError", "message": "empty input"}, "stdout": "", "args_after": [""], "kwargs_after": {"strict": true}, "src": "tests"}
```

| Field | Meaning |
| --- | --- |
| `fn` | The exported function called. |
| `args`, `kwargs` | Its arguments as passed, encoded (see [Values](#values)). |
| `ok` | The return value. Present (possibly `null`) when the call returned. |
| `err` | The exception: `type` (`ValueError` for built-ins, `package.module.QualName` otherwise) and `message`. |
| `crash` | The signal name (`SIGSEGV`), when a C original crashed. |
| `timeout` | `true` when the call did not finish in time. |
| `stdout` | What the call printed. Always present. |
| `args_after`, `kwargs_after` | The arguments after the call, so a function that mutates them is checked on that too. For a `timeout` or `crash` there is nothing to read back: they repeat `args` and are not compared. Always present, and always written by whoever ran the call: there is no default. `record` must snapshot the arguments *before* the call and pass that as `args`; passing the post-call objects as both would record a mutated input and let a no-op port pass. `Case.returned` and `Case.raised` snapshot every argument when the case is built, so later mutation of the caller's objects cannot leak into the recorded input. |
| `src` | Where the case came from: `generated`, `inputs`, `tests` or `fuzz`. |

Exactly one of `ok`, `err`, `crash`, `timeout` is present. A line is refused when a field is
missing, unknown or of the wrong type, when it has none or several outcomes, when `err` lacks
`type` or `message`, when `crash` is not a signal name, or when `timeout` is not `true`. Keyword
argument names must be strings.

The same call (`fn`, `args`, `kwargs`) recorded twice must have the same outcome, as `diff` would
compare it: the error message counts only when `settings.compare_messages` is true. If it does
not, the original is nondeterministic (pin the clock and random) or a case was altered, and the
recording is refused.

**What compares.** These rules are enforced by `diff` and `gate` ([diff.md](diff.md), [gate.md](gate.md)), not by this module;
they are listed here so the format carries what they need.

- The outcome kind, the value, `stdout` and the arguments after the call all compare.
- An exception compares by `type`; its `message` only when the sidecar's
  `settings.compare_messages` is true.
- A crash or timeout of the port never matches a recorded `err` or `ok`.
- A recorded `timeout` matches only a port timeout. A recorded `crash` is undefined behavior:
  `diff` counts those cases apart from the N/N it reports, so they never make a port look more
  correct than it is. The full rules are in [diff.md](diff.md#what-matches).

## Values

Values are JSON where JSON can hold them exactly, and a one-key marker object otherwise.
Decoding gives back the same type and value: `True`, `1` and `1.0` stay distinct (also as set
members and dict keys), as do lists and tuples, and `-0.0` and `0.0`.

Each value has exactly one encoding, so equal values give equal bytes and hashes. Decoding
refuses anything else: `{"$int": 1.9}`, `{"$set": "abc"}`, an unsorted set, a small int written
as `{"$int": "5"}` or a big one written as a plain number.

| Python value | Encoded as |
| --- | --- |
| `None`, `bool`, `str` | JSON `null`, `true`/`false`, string |
| `int` with \|n\| ≤ 2**53 | JSON number |
| `int` beyond that | `{"$int": "123456789012345678901"}` |
| `float` | JSON number, always written with a fraction or exponent (`3.0`, never `3`) |
| NaN, ±infinity | `{"$float": "nan"}`, `{"$float": "inf"}`, `{"$float": "-inf"}`. The sign of a NaN is not kept. |
| `str` holding lone surrogates | `{"$str": [code points]}` |
| `bytes`, `bytearray` | `{"$bytes": "hex"}`, `{"$bytearray": "hex"}` |
| `list` | JSON array |
| `tuple` | `{"$tuple": [...]}` |
| `set`, `frozenset` | `{"$set": [...]}`, `{"$frozenset": [...]}`, items sorted so the file is deterministic |
| `dict` with string keys, none starting with `$` | JSON object, key order kept |
| any other `dict` | `{"$dict": [[key, value], ...]}`, order kept |

- A subclass of `int`, `float` or `str` is recorded as its plain value.
- Anything else (functions, open files, class instances, `Decimal`, `datetime`, numpy arrays)
  raises `UnencodableValue`. `record` must count and report such cases, never drop them silently.
  Support for `Decimal`, `datetime` and dataclasses by value can be added as new markers.
- Ints beyond 2**53 are kept exact. Ints beyond 64 bits are the ones a Mojo `Int` cannot hold;
  `diff` recognizes them from the decoded value. The function-wide `int-beyond-i64` known
  difference that accepts them lives in `known-diffs.jsonl` (#8), not in the recording.

## `recording.json`

```json
{
  "schema": "mojo-anything/recording@1",
  "unit": {"language": "python", "module": "colorsys"},
  "fingerprint": {
    "files": {"colorsys.py": "sha256 of the file"},
    "python": "3.13.5",
    "platform": "linux-x86_64",
    "tz": "UTC",
    "locale": "C.UTF-8"
  },
  "settings": {"compare_messages": false, "float_tolerance": null},
  "cases": {"count": 2400, "sha256": "sha256 of the header and the first `count` lines"},
  "appended": {"count": 0, "sha256": "sha256 of the lines fuzz appended after them"}
}
```

- `fingerprint` is filled by `record`: every source file of the unit **and its import closure**,
  the runtime version (Python, or for C the compiler and flags), and the environment facts that
  change results. A later `record` or `gate` that computes a different fingerprint calls the
  recording stale. The Mojo version is not part of it: it changes the port, not the original.
- `settings` are fixed at record time. Loosening one later (a tolerance, message comparison off)
  is a new recording, not an edit.
- `cases.sha256` hashes a canonical header (`schema`, `unit`, `fingerprint`, `settings`)
  followed by the first `count` lines, so editing, removing or truncating a case, or loosening a
  setting or changing the fingerprint afterwards, is detected.
- `appended` accounts for the cases `fuzz` added after the recorded ones
  (`append_fuzz_cases`), with their own hash; a line neither section accounts for is refused.

**What the hashes do and do not stop.** They are plain, unkeyed SHA-256: they catch accidental
edits and an agent editing `cases.jsonl` or a setting, but not one that also rewrites the sidecar
with fresh hashes. Deliberate tampering is `gate`'s to catch ([gate.md](gate.md)): it re-runs the
original on every recorded call and on held-out inputs, and compares against baselines kept
outside the port's files.

## Reading a recording

`read_recording` fails, saying what to do about it (record again, pin the clock), when:

- either file is missing, or the sidecar is not a JSON object or names another schema;
- `unit`, `fingerprint` or `settings` is missing or malformed (an empty fingerprint is refused:
  staleness could not be checked);
- `cases` or `appended` does not hold a count and a hash, or the recorded count is below 1;
- `cases.jsonl` does not end with a newline, or holds a different number of lines than the
  sidecar accounts for;
- either hash does not match;
- an appended line is not from `fuzz`;
- a line is malformed (reported with its line number), or the same call has two outcomes.

A check that cannot run is an error, never a pass (DECISIONS.md V4).

## Writing a recording

`write_recording` refuses an empty recording or a malformed header, then writes `cases.jsonl`
and `recording.json`, each to a temporary file that is synced and renamed into place. If the
process dies between the two, the old sidecar no longer matches the new cases and the recording
is refused rather than half-trusted.

Both functions verify the result in memory before writing anything, so a refused recording or
append leaves the files as they were.

`append_fuzz_cases` appends cases marked `"src": "fuzz"` and rewrites the `appended` section.
While it replaces the two files it keeps the previous pair as `cases.jsonl.bak` and
`recording.json.bak`, removed once both are written; if the process dies in between, copying them
back restores the last good recording (`fuzz` will do that automatically, #9). Locking against
concurrent writers comes with `record` (#5).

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
| `args_after`, `kwargs_after` | The arguments after the call, so a function that mutates them is checked on that too. Always present. |
| `src` | Where the case came from: `generated`, `inputs`, `tests` or `fuzz`. |

Exactly one of `ok`, `err`, `crash`, `timeout` is present. A line missing a field, or with
none or several outcomes, is refused.

**What compares.** `diff` compares the outcome kind, the value, `stdout` and the arguments after
the call. An exception compares by `type`; its `message` only when the sidecar's
`settings.compare_messages` is true. A crash or timeout of the port never matches a recorded
`err`. These rules belong to `diff` and `gate` and are listed here so the format carries what they
need.

## Values

Values are JSON where JSON can hold them exactly, and a one-key marker object otherwise.
Decoding gives back the same type and value: `True`, `1` and `1.0` stay distinct, as do lists
and tuples, and `-0.0` and `0.0`.

| Python value | Encoded as |
| --- | --- |
| `None`, `bool`, `str` | JSON `null`, `true`/`false`, string |
| `int` with \|n\| ≤ 2**53 | JSON number |
| `int` beyond that | `{"$int": "123456789012345678901"}` |
| `float` | JSON number, always written with a fraction or exponent (`3.0`, never `3`) |
| NaN, ±infinity | `{"$float": "nan"}`, `{"$float": "inf"}`, `{"$float": "-inf"}` |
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
  `diff` recognizes them from the decoded value for the function-wide `int-beyond-i64` known
  difference.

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
  "cases": {"count": 2400, "sha256": "sha256 of the first `count` lines of cases.jsonl"}
}
```

- `fingerprint` is filled by `record`: every source file of the unit **and its import closure**,
  the runtime version (Python, or for C the compiler and flags), and the environment facts that
  change results. A later `record` or `gate` that computes a different fingerprint calls the
  recording stale. The Mojo version is not part of it: it changes the port, not the original.
- `settings` are fixed at record time. Loosening one later (a tolerance, message comparison off)
  is a new recording, not an edit.
- `cases.count` and `cases.sha256` make an edit, a removal or a truncation detectable.

## Reading a recording

`read_recording` fails, with the command that fixes it, when:

- either file is missing, or the sidecar is not JSON or names another schema;
- the sidecar does not say how many cases were recorded, or says zero;
- `cases.jsonl` holds fewer lines than recorded, or its first `count` lines do not hash to the
  recorded value;
- a line after the first `count` was not appended by `fuzz` (`"src": "fuzz"`);
- a line is malformed.

A check that cannot run is an error, never a pass (DECISIONS.md V4).

## Writing a recording

`write_recording` writes `cases.jsonl` and then `recording.json`, each to a temporary file that
is synced and renamed into place. If the process dies between the two, the old sidecar no longer
matches the new cases and the recording is refused rather than half-trusted.

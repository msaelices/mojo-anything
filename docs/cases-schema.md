# Recording format

Two files in the unit's directory, read and written by `mojo_anything/cases.py`:

- `cases.jsonl`: what the original did, one call per line.
- `recording.json`: the sidecar: schema, fingerprint of the original, record-time settings, case
  count and hash.

Schema id: `mojo-anything/recording@1` for functions, `mojo-anything/recording@2` for a unit with ported classes (see below), `mojo-anything/recording@3` for one with a class hierarchy (see below), `mojo-anything/recording@4` for one whose fields hold instances (see below), `mojo-anything/recording-c@1` for a C unit (see below), bumped by any change to either file's shape.

## `cases.jsonl`

```json
{"fn": "rgb_to_hsv", "args": [0.2, 0.4, 0.4], "kwargs": {}, "ok": {"$tuple": [0.5, 0.5, 0.4]}, "stdout": "", "args_after": [0.2, 0.4, 0.4], "kwargs_after": {}, "src": "generated"}
{"fn": "parse", "args": [""], "kwargs": {"strict": true}, "err": {"type": "ValueError", "message": "empty input"}, "stdout": "", "args_after": [""], "kwargs_after": {"strict": true}, "src": "tests"}
```

| Field | Meaning |
| --- | --- |
| `fn` | The exported function called. |
| `args`, `kwargs` | Its arguments as passed, encoded (see [Values](#values)). |
| `ok` | The return value (possibly `null`), when the call returned. |
| `err` | The exception: `type` (`ValueError` for built-ins, `package.module.QualName` otherwise) and `message`. |
| `crash` | The signal name (`SIGSEGV`), when a C original crashed. |
| `timeout` | `true`: the call did not finish in time. |
| `stdout` | What the call printed. Always present. In a C unit's recording (`recording-c@1`) a timeout's is `""` and a crash's ends at its last newline ([record.md](record.md#c-units-19)). |
| `args_after`, `kwargs_after` | The arguments after the call, so in-place mutation is checked. After a `timeout` or `crash` they repeat `args` and are not compared. Always present, written by whoever ran the call; no default. `record` must snapshot the arguments *before* the call and pass that as `args`: post-call objects in both would record a mutated input and let a no-op port pass. `Case.returned` and `Case.raised` snapshot every argument when the case is built, so later mutation of the caller's objects cannot leak in. |
| `src` | Origin: `generated`, `inputs`, `tests` or `fuzz`. |
| `errno` | Only in a C unit's recording (`recording-c@1`), on exactly the calls that returned: `errno` after the call, set to 0 before it. |
| `self`, `self_after` | Only for a call on an instance of a ported class (`recording@2`, [classes.md](classes.md)): the instance's fields before and after the call, by name, in the class's order. `fn` is then `Class.__init__` (no `self`; `self_after` exactly when it returned) or `Class.method` (both always; after a `timeout` or `crash`, `self_after` repeats `self`). |

Exactly one of `ok`, `err`, `crash`, `timeout` is present. A line is refused when a field is
missing, unknown or mistyped, it has zero or several outcomes, `err` lacks `type` or `message`,
`crash` is not a signal name, or `timeout` is not `true`. Keyword argument names must be strings.

The same call (`fn`, `args`, `kwargs`) recorded twice must have the same outcome as `diff` compares
it (the message counts only when `settings.compare_messages` is true). Otherwise the original is
nondeterministic (pin the clock and random) or a case was altered, and the recording is refused.

**What compares.** Enforced by `diff` and `gate` ([diff.md](diff.md), [gate.md](gate.md)), not
this module; listed so the format carries what they need.

- Outcome kind, value, `stdout` and arguments after the call.
- An exception by `type`; `message` only when `settings.compare_messages` is true.
- A port crash or timeout never matches a recorded `err` or `ok`.
- A recorded `timeout` matches only a port timeout. A recorded `crash` is undefined behavior:
  `diff` counts those cases apart from its N/N, so they never make a port look more correct than
  it is. Full rules: [diff.md](diff.md#what-matches).

## Values

JSON where JSON holds the value exactly, a one-key marker object otherwise. Decoding gives back the
same type and value: `True`, `1` and `1.0` stay distinct (also as set members and dict keys), as do
lists and tuples, and `-0.0` and `0.0`.

Each value has exactly one encoding, so equal values give equal bytes and hashes. Decoding refuses
anything else: `{"$int": 1.9}`, `{"$set": "abc"}`, an unsorted set, a small int as
`{"$int": "5"}` or a big one as a plain number.

| Python value | Encoded as |
| --- | --- |
| `None`, `bool`, `str` | JSON `null`, `true`/`false`, string |
| `int` with \|n\| ≤ 2**53 | JSON number |
| `int` beyond that | `{"$int": "123456789012345678901"}` |
| `float` | JSON number, always with a fraction or exponent (`3.0`, never `3`) |
| NaN, ±infinity | `{"$float": "nan"}`, `{"$float": "inf"}`, `{"$float": "-inf"}`. A NaN's sign is not kept. |
| `str` holding lone surrogates | `{"$str": [code points]}` |
| `bytes`, `bytearray` | `{"$bytes": "hex"}`, `{"$bytearray": "hex"}` |
| `array.array` | `{"$array": [typecode, [items]]}`, a numeric typecode (`bBhHiIlLqQfd`), each item encoded as an int or float is |
| `numpy.ndarray` | `{"$ndarray": [dtype, [items]]}`, a one-dimensional C-contiguous array of dtype `int8` to `uint64`, `float32` or `float64`, native byte order; decoded as a new array (reading a recording that holds one needs NumPy). Others cannot be recorded |
| `memoryview` | `{"$memoryview": [format, [items]]}`, a one-dimensional C-contiguous view of a native numeric format (the same letters; `@i` is `i`); decoded as a view over a new `array.array`, writable (whether the caller's was read-only is not kept: record refuses a function that writes into its view). Others cannot be recorded |
| `list` | JSON array |
| `tuple` | `{"$tuple": [...]}` |
| `set`, `frozenset` | `{"$set": [...]}`, `{"$frozenset": [...]}`, items sorted for a deterministic file |
| `dict` with string keys, none starting with `$` | JSON object, key order kept |
| any other `dict` | `{"$dict": [[key, value], ...]}`, order kept |
| an instance of a ported class (`recording@2`) | `{"$obj": ["module.QualName", {"field": value, ...}]}`, fields in the class's order; compared by fields, never by `__eq__` |
| an instance, `recording@4` | `{"$obj": ["module.QualName", {"field": value, ...}, k]}` the first time the case's walk meets it, `k` counting from 0; `{"$ref": k}` each later time (see `recording@4` below) |
| a method's result that **is** `self` | `{"$self": true}`: identity, which a copy does not match; only as the whole result of a method (not a constructor's, not nested, not in arguments or fields); in `recording@4` also wherever an instance may be in a method's arguments and result (inside a result: a node built on `self`; in arguments: `n.combine(n)`, or `self` put in a list argument), never in a field outside `nodes`, a set or a dict key |
| `NotImplemented` (`recording@2` only) | `{"$NotImplemented": true}` |

An instance is never a field of another (a field cannot hold an instance, docs/classes.md; in `recording@4`, only a field its class lists in `nodes`), a set member or a dict key (at any depth, in `recording@4`): such a case is refused and counted, since two distinct instances with equal fields are two members in Python and one here.

- A subclass of `int`, `float` or `str` is recorded as its plain value.
- Anything else (functions, open files, instances of classes that are not ported, `Decimal`, `datetime`, numpy arrays of other shapes or dtypes)
  raises `UnencodableValue`. `record` must count and report such cases, never drop them silently.
  New markers can add `Decimal`, `datetime` and dataclasses by value.
- Ints beyond 2**53 are kept exact. Ints beyond 64 bits are what a Mojo `Int` cannot hold; `diff`
  recognizes them from the decoded value. The function-wide `int-beyond-i64` known difference that
  accepts them lives in `known-diffs.jsonl` (#8), not in the recording.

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

- `fingerprint`, filled by `record`: every source file of the unit **and its import closure**, the
  runtime version (Python, or for C the compiler and flags), and environment facts that change
  results. A later `record` or `gate` computing a different one calls the recording stale. The Mojo
  version is not included: it changes the port, not the original.
- `unit.arrays` (Python, when a recorded function takes an `array.array`, a `memoryview` or a
  NumPy array): `{function: {parameter: typecode}}` (a dtype name for a NumPy array), from the real
  calls; fuzz and gate draw arrays (or views over arrays) of that typecode.
- `settings` are fixed at record time. Loosening one (a tolerance, message comparison off) means a
  new recording, not an edit.
- `cases.sha256` hashes a canonical header (`schema`, `unit`, `fingerprint`, `settings`) then the
  first `count` lines, so editing, removing or truncating a case, loosening a setting or changing
  the fingerprint afterwards is detected.
- `appended` accounts, with its own hash, for cases `fuzz` added after the recorded ones
  (`append_fuzz_cases`); a line neither section accounts for is refused.
- **`recording@2`**, for a unit with ported classes: `unit.classes` maps each class to its
  qualified name and its field names in order, `{"Stack": {"qualname": "m.Stack", "fields":
  ["items"]}}`, covered by `cases.sha256` like the rest of the header. Every state a case holds
  (`self`, `self_after`, each `$obj`) must have exactly its class's fields, in that order, so a
  port renaming or adding a field is refused when the recording is read. The call key that must
  have one outcome is `(fn, self, args, kwargs)`: the same method and arguments on two states are
  two calls. A recording without classes is `recording@1`, byte for byte as before; both are
  read, and a schema that does not match the unit is refused.
- **`recording@3`**, for a unit with a class hierarchy ([hierarchies.md](hierarchies.md), #85):
  as `recording@2`, and every class of `unit.classes` also names its `base`, another class of
  the table or `null` (`{"Lit": {"qualname": "m.Lit", "fields": ["line", "v"], "base": "Expr"}}`),
  with no cycle. A call is recorded under the class of the instance it is made on (`Lit.describe`,
  even when `describe` is inherited), and a `$obj` names that class. A unit whose classes have no
  base stays `recording@2`, byte for byte.
- **`recording@4`**, for a unit whose fields hold instances ([hierarchies.md](hierarchies.md),
  part 2): as `recording@3`, and every class also lists its `nodes`, the fields that hold
  instances (`{"App": {..., "base": null, "nodes": ["f", "a"]}}`); no other field holds one.
  A case's instances are numbered, so sharing is recorded: the walk visits `self`, `args`,
  `kwargs`, `ok`, `args_after`, `kwargs_after`, then `self_after` (whatever order the line's keys
  have), each value depth first, an instance's fields in order. The first meeting of an instance
  is `$obj` with its number, `k` counting from 0 in that order; each later one is `{"$ref": k}`.
  `self` itself is never numbered: it is `$self` wherever it is met (in a method's arguments or
  result), so a port that copies it differs. `nodes` lists fields in the class's order. A case is
  decoded whole, so a `$ref` names one object of the case: `App(n, n)` reads back with its two
  fields one object, `App(n, Lit(1))` with two. The call key is the encoding of `self`, `args` and
  `kwargs` in one numbering, sharing included (a fresh case gets the same key as the recorded one).
  Sharing between values is kept only through a case's line: a case built from separate snapshots
  (`Case.returned`) holds copies. A `$ref` to an instance still being walked (a cycle), a number out of
  walk order, and an instance inside a set or a dict key are refused.

**What the hashes do and do not stop.** Plain, unkeyed SHA-256 catches accidental edits and an
agent editing `cases.jsonl` or a setting, not one that also rewrites the sidecar with fresh hashes. Deliberate tampering is `gate`'s job ([gate.md](gate.md)): it re-runs the
original on every recorded call and on held-out inputs, against baselines kept outside the port's
files.

- **`recording-c@1`**, for a C unit (#19, [record.md](record.md#c-units-19)): `unit` is
  `{"language": "c", "source": "unit.c", "char": "signed" | "unsigned", "functions": {name: {"params": [...], "returns": {...}}}}`,
  each parameter `{"name", "kind": "scalar" | "string" | "buffer" | "out" | "struct", ...}` with its C
  type, so a later change of a signature is a new recording. The fingerprint holds the unit's files
  (the source and the headers of its own it includes), the compiler's `--version` line, `CFLAGS`
  (`shlex.join`ed), `cc_args` (words given in `CC` after the compiler, only when there are some), the
  platform and the locale (`C`); diff alone takes a different compiler version (the same compiler)
  or `-O` level once
  the original, run again here, gives every recorded result ([diff.md](diff.md), #152). A call
  that returned carries `errno`; no other line does. Keyword
  arguments are always empty.

## Reading a recording

`read_recording` fails, saying what to do (record again, pin the clock), when:

- either file is missing, or the sidecar is not a JSON object or names another schema;
- `unit`, `fingerprint` or `settings` is missing or malformed (an empty fingerprint is refused:
  staleness could not be checked);
- `cases` or `appended` lacks a count and a hash, or the recorded count is below 1;
- `cases.jsonl` does not end with a newline, or its line count differs from what the sidecar
  accounts for;
- either hash does not match;
- an appended line is not from `fuzz`;
- a line is malformed (reported with its line number), or the same call has two outcomes.

A check that cannot run is an error, never a pass (DECISIONS.md V4).

## Writing a recording

`write_recording` refuses an empty recording or a malformed header, then writes `cases.jsonl` and
`recording.json`, each via a synced temporary file renamed into place. If the process dies between
the two, the old sidecar no longer matches the new cases: the recording is refused, not
half-trusted.

Both functions verify the result in memory before writing, so a refused recording or append leaves
the files as they were.

`append_fuzz_cases` appends cases marked `"src": "fuzz"` and rewrites `appended`. While replacing
the two files it keeps the previous pair as `cases.jsonl.bak` and `recording.json.bak`, removed once
both are written; if the process dies in between, copying them back restores the last good
recording (`fuzz` will do that automatically, #9). Locking against concurrent writers comes with
`record` (#5).

# `record`

Runs the original on generated edge cases and on your own inputs, and writes what each call
returned or raised, printed, and left in its arguments to a recording (`cases.jsonl` and
`recording.json`, see [cases-schema.md](cases-schema.md)).

> **Recording runs the original's real code.** Work on a copy of the project, and point anything
> with side effects (files, databases, network) at test resources.

```sh
pixi run python -m mojo_anything.record path/to/unit.py --out recordings/unit
pixi run python -m mojo_anything.record colorsys --out recordings/colorsys      # an importable module
```

| Option | Meaning |
| --- | --- |
| `--fn NAME` | Record only this function (repeatable). Default: every public function defined in the unit. |
| `--inputs FILE` | Extra calls, one per line: `{"fn": name, "args": [...], "kwargs": {...}}`, values encoded as in the schema. Recorded with `"src": "inputs"`. |
| `--cases N` | Generated cases per function (default 200). |
| `--seed S` | Generator seed (default 0). The same unit, seed and count give the same `cases.jsonl`. |
| `--timeout SECONDS` | Limit per call (default 5). A call that runs longer is recorded as a timeout and the original is restarted. |
| `--messages` | Compare exception messages too, not only their types. |
| `--float-tolerance X` | Accepted relative float difference, decided by the user. Above 1e-6 it also needs `--allow-large-tolerance`. |

## What it generates

From type hints when the function has them (`int`, `float`, `str`, `bool`, `bytes`, `None`,
unions, `list`, `tuple`, `set`, `dict`, `Literal`). Edge values come first: 0, ±1, 32- and 64-bit
boundaries and beyond; ±0.0, halves, thirds, the smallest and largest floats, NaN and infinities;
empty, non-ASCII, combining, Turkish, Arabic-Indic digit and emoji strings. Then seeded random draws.
Parameters with defaults are left out in a third of the calls, so defaults are exercised too.

Without a hint, a parameter takes its default's type, or is treated as a number when the body
only does arithmetic and comparisons with it; every fourth numeric case passes a real int, which
is what exposes float-only ports. Anything else gets a mix of types (`int(s)`, `s * "ab"` or
`s.lower()` do not make a parameter a number). If more than half a function's cases raise,
`record` warns: the generated inputs probably have the wrong types; add hints or `--inputs`.

## What it leaves out, and why

A function whose behavior a recording cannot capture is left out and listed with its reason:

- generators, async functions, `*args` or `**kwargs`;
- a parameter that is called (a callback), or typed `Callable`;
- reading the environment (`os.environ`, `os.getenv`), the clock or random (`time`, `random`,
  `datetime`, `uuid`, `secrets`) — `--pin-clock` will come later;
- module state that changes after import: a name some function in the module rebinds through
  `global`, assigns into or mutates with `append`, `update` and the like. A module-level table
  that is only read is fine;
- a mutable default argument.

## When it refuses to write

`record` writes the whole recording or nothing, under a per-unit lock, and keeps the previous
recording when it fails. It fails when:

- any call cannot be recorded (a result or an argument the schema cannot hold): nothing is
  dropped silently;
- the same call gave two different outcomes (the original is nondeterministic);
- a case would contain the value of a secret-named environment variable (`*TOKEN*`, `*SECRET*`,
  `*PASSW*`, `*API_KEY*`, ...);
- an `--inputs` line names a function that is not recorded, or is malformed.

## How it runs the original

In a separate Python process started fresh, with stdin from `/dev/null`. Calls get fresh copies of
their arguments, so the recorded input is the value before the call. Output is captured from
`sys.stdout` (not from file descriptor 1, so output written by C extensions directly is not
seen). A process that dies is recorded as a crash with its signal.

The fingerprint covers the unit's file, every module it imported outside Python's standard
library (by content), the Python version, platform, time zone and locale.

## Limits for now

- A unit is imported as a top-level module: a module inside a package that uses relative imports
  cannot be recorded yet.
- `--from-tests` (recording the calls your test suite makes) is #6; `--pin-clock` is a follow-up.

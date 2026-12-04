# `analyze`

Says, before any port, whether the installed Mojo can port a unit, and why not. It is blocking
(DECISIONS.md F1): `bridge new` runs it and refuses a unit judged not portable.

```sh
pixi run python -m mojo_anything.analyze path/to/unit.py            # one unit
pixi run python -m mojo_anything.analyze path/to/unit.py --fn name  # only these functions
pixi run python -m mojo_anything.analyze src/                       # every .py file, best first
pixi run python -m mojo_anything.analyze src/ --json                # the same, for agents
```

Exit status: 0 when every unit can be ported, 1 when one cannot, 2 when a target could not be
judged (a missing file; the other targets are still reported).

## Verdicts

| Verdict | Means |
| --- | --- |
| `portable` | every function to port has a Mojo form, community packages that import included |
| `portable with calls into Python` | it needs calls back into Python, each listed; the port declares them (DECISIONS.md S3, [gate.md](gate.md#declaring-calls-into-python)) |
| `not portable today` | a blocker, named at `file:line` |

The unit is the functions to port: those named with `--fn`, else every exported function (public,
defined in the file; a private one, `_crc32`, only when named, and a unit with nothing but
private functions says so). Without `--fn`, a function that cannot be ported is **left out**, with why,
as `bridge` leaves it out, and the verdict is about the rest. With `--fn`, it blocks the unit.

Each finding has a kind:

| Kind | What it does to the verdict |
| --- | --- |
| `blocks` | not portable today |
| `python` | a call into Python: a module with no Mojo form and no community package that imports, an installed package, a parameter or result whose hinted type has no Mojo form, reading files |
| `package` | none, but the port needs the community package named |
| `risk` | none: a trap to port with care, with the matrix's note (`/` on ints, slices, `round`, a missing type hint, ...) |
| `speed` | none: with `--speed`, the original does so little work per call that a port of the function alone is unlikely to be much faster (below) |

## What decides

The rule is shared with `bridge` (DECISIONS.md F3):

1. **The language.** Only `.py` units are judged. A C unit is refused until its check exists
   (#20); any other language is refused (S1). A file that cannot be read or parsed is refused at
   the error, never skipped.
2. **What `record` can observe** (F4). The same rule `record` and `bridge` apply, run in the
   worker next to the original: generators, async, `*args`, callbacks, the environment, the
   clock and random, mutable defaults, module state that changes. A unit that cannot be imported
   is refused.
3. **The capability matrix** for the installed Mojo ([capabilities.md](capabilities.md)). Each
   function is scanned, with the project code it reaches: its helpers, the classes it uses, the
   module-level values it reads (`WORD = re.compile(...)` needs a regex), names from star imports,
   and code of sibling modules. Standard-library modules are never scanned as project code, even
   for a unit that lives among them: the matrix judges them. A function not defined by a `def`
   analyze can read is not portable. Constructs are weighed by their status: a `trap` is a risk; an
   `unsupported` one by its `fallback` (`rewrite`: a risk; `python`: a call; `none`: a blocker,
   as inheritance, generators, async and module-level state are). A class that is an exception
   or an `Enum` is a trap, not a hierarchy. Each imported name is looked up: a `partial` stdlib
   module is a risk, a `missing` one a rewrite (a risk, where the matrix says `fallback: rewrite`:
   `enum`, `collections.defaultdict`), a package (if a community candidate imports) or a call, an
   installed package a call. A module imported in a `try` that catches `ImportError` (an
   optional accelerator) and not installed where the original runs is a risk: the original
   takes the path without it. An `Enum` or exception base of a class is judged by its trap.
4. **The boundary.** A parameter or result hinted with a type `bridge` cannot convert crosses as
   a `PythonObject`: a call. An `Int` there may overflow: a risk.

For a Mojo without a matrix (a nightly), the newest older matrix is used and the report says so.

A finding shared by several functions is listed once, with every function and line.

## Work per call

A port is called through the bridge: its arguments are converted in, its result out, through a
Python shim. That costs about 400 ns a call with scalar arguments (`bench` measured 360 to 830 ns
on colorsys's and bridgekit's ports), plus about 200 ns for each list, tuple, set or dict item
converted at the boundary; strings are cheap. A function whose original does less than three such
crossings of work per call is unlikely to be much faster ported alone, however fast its Mojo:
port it together with the loop that calls it.

`--speed` estimates this. It **runs the original's code**, as `record` does: each function to port
on 50 generated calls (`--inputs FILE`, in record's format, for one unit, times up to 50 of its
real calls instead; names and values are checked first), timing those that return the way
`bench` times (short and unpinned: an estimate). Generated inputs are
small (a few items per list, short strings), so a finding on them says so: check it against the
sizes the function really gets. Each function is timed in its own worker, in a scratch folder
(relative paths land there), with its output discarded and its memory capped at 4 GiB more than it has; a call
over 0.1 s, a first pass over 2 s, calls already far above the threshold, or a function still
running after 30 s (C code the limit cannot interrupt) end the estimate: that is work enough. A function another ported function
calls is not judged (its caller is the one crossing the bridge), unless they call each other. One that no call reaches gets an
informational line that does not count in the ranking. `bridge new` never times.

## Ranking

Units are listed best first: by verdict, then fewest blockers, calls into Python, functions with
too little work per call (with `--speed`), packages and risks.

## Limits

The scan reads code, not types: `/` is a risk wherever it appears, since it is wrong only on ints.
Names reached in other ways than by name (`getattr`, a dict of functions) are not followed;
`record` refuses computed attribute lookups.

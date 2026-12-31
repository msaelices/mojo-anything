---
name: mojo-anything
description: Port the slow part of a Python codebase to Mojo, one unit at a time, verified against the original. Use when the user asks to rewrite, port, speed up or accelerate Python code in Mojo. It checks first whether today's Mojo can port the unit at all, and stops when it cannot.
---

# mojo-anything

Rewrite one Python unit (a module, or some of its functions) in Mojo so Python callers keep
calling it, and prove the port behaves exactly like the original. The original is the source of
truth: the port keeps its behavior, bugs included. **A port is done only when `gate` passes.**

The loop:

```
analyze -> (user approves) -> bridge -> record -> port -> diff -> fuzz -> bench -> gate -> [optimize] -> report
```

## Before you start

1. **The tooling.** Every step runs `mojo-anything <tool> ...`, the script `bin/mojo-anything`
   of a checkout of <https://github.com/msaelices/mojo-anything>. If this skill's folder is
   `skills/mojo-anything` inside such a checkout (as when installed as a Claude Code plugin), the
   script is `../../bin/mojo-anything` from this file; otherwise ask the user before cloning it
   (for example to `~/.local/share/mojo-anything`). It needs [pixi](https://pixi.sh) and Linux
   x86-64 or macOS on Apple silicon; the first run installs Mojo 1.3 in the checkout. Below,
   `MA` is the script's path. Run it from the user's project (paths are read from there). Give
   units as `.py` paths; a module name works only for an installed module. The checkout's
   `docs/*.md` (`record.md`, `cases-schema.md` for value formats, `gate.md`) explain every tool;
   their examples run from the checkout (`pixi run python -m mojo_anything.<tool> ...`): from the
   user's project, run `$MA <tool>` with the same arguments.
2. **The original runs in the checkout's environment** (Python 3.13), not the user's. If its
   imports are missing there, analyze says `cannot be imported`: an environment problem, not a
   Mojo limit. Tell the user, who can add the packages to the checkout
   (`pixi add --manifest-path <checkout>/pixi.toml --pypi <package>`); the same holds for what
   the user's tests need with `--from-tests`. This edits the checkout's `pixi.toml` and lock,
   and a plugin update drops it: tell the user.
3. **Isolation.** diff, fuzz, bench and gate run the port shut off from the original by the
   kernel (Linux Landlock). Elsewhere (macOS) they fail unless run with `--no-isolation`, which
   loosens every verdict and is the user's decision: ask once, before starting, and pass it to
   all four.
4. **Mojo knowledge.** What you remember of Mojo is outdated (`fn`, `inout`, `owned`, `read`,
   `alias`, `@value` no longer compile). Load the `mojo-syntax` and `mojo-python-interop` skills from
   [modular/skills](https://github.com/modular/skills) before writing Mojo. If they are not
   installed, tell the user how (`/plugin marketplace add modular/skills` then
   `/plugin install mojo-skills@modular`, or `npx skills add modular/skills --skill mojo-syntax
   --skill mojo-python-interop`), then carry on without them: the docs and the compiler suffice,
   only slower. Check anything version-sensitive with the Mojo docs MCP server
   (`https://mojo-mcp.modular.com/mcp/`) or <https://mojolang.org/llms.txt>. When a skill and the
   compiler disagree, the compiler wins.
5. **A safe place.** `record` runs the original's real code on hundreds of inputs. Work in the
   user's project under git (gate's baseline is checked against `HEAD`), and point anything with
   side effects (files, databases, network) at test resources. If the unit has side effects you
   cannot contain, stop and ask.

Folders, by convention: the port in `ports/<unit>/`, the recording in `recordings/<unit>/`.
Keep them apart: the port must never read the recording, and tools refuse a recording inside the
port folder.

## 1. analyze: can it be ported today?

```sh
$MA analyze path/to/unit.py            # or a folder, to rank candidates
$MA analyze path/to/unit.py --fn a --fn b  # only the functions or classes the user wants ported
```

Three verdicts: `portable`; `portable with calls into Python` (each call listed); `not portable
today` (each blocker at `file:line`). Without `--fn`, functions and classes that cannot be ported
are **left out**, with why. `risk` lines are traps to port carefully, each with the matrix's note.
Module-level functions and classes are ported. A class is ported whole, as a struct with all its
methods, or refused whole, each reason at `file:line`: it needs no base class, no decorator (on the
class, `@dataclass` included, or on a method: `@property`, `@staticmethod`, ...), no field that
holds an instance of a mutable class, and no list or dict field the caller passed in or the class
hands out (`docs/classes.md` has the full list). Classes whose fields hold instances, never changed
after `__init__` and never compared by identity, are ported with their nodes kept in an arena: a
method takes `me` (its node's id) and the `arena`, and reaches nodes only through `arena[id]` and
`arena.add(node)`, as the arena block bridge writes in `port.mojo` shows
(`docs/hierarchies.md`, part 2). A closed hierarchy of the unit's own classes (single
inheritance, no base from outside but `abc.ABC` on the root) is ported whole as a Mojo `union`, a
struct per class; an abstract class's struct comes written, refusing as Python does
(`docs/hierarchies.md`); a generator stays in Python: tell the user which.

When the user wants speed, ask whether analyze may run the functions (`--speed`, with real calls
in `--inputs` when you have them); like record, it runs the original's code. A `speed` line
means the original, on those inputs, does less work per call than a few bridge crossings, so
ported alone it is unlikely to be much faster. Say so, ask about real input sizes, and suggest
porting (and analyzing) the loop that calls it instead.

- **Not portable today: stop.** Tell the user the blockers as analyze gives them, and what would
  change the verdict (fewer functions with `--fn`, a refactor of the original they could choose
  to make, a later Mojo). Never work around a blocker silently, and never port anyway.
- **Otherwise, show the verdict and wait for the user's yes** before going on: what will be
  ported, what is left out, every call into Python and every package it needs. A package that
  "builds from its source" is fetched from the repository and commit analyze names, its license
  checked, and built: say which, and run the `capabilities source NAME --yes` it gives only with
  the user's yes (without `--yes` it prints the same plan and fetches nothing). Then the port
  imports it by the name analyze gives, and `bridge build` uses it.

## 2. bridge: the stubs and the bindings

```sh
$MA bridge new path/to/unit.py --out ports/<unit> [--fn a --fn b]
```

It writes `port.mojo` (one stub per function and a struct stub per class, typed from the hints:
yours to edit, never overwritten), the bindings and a Python shim (generated: never edit them). It
runs analyze itself and refuses what analyze refuses.

For a C unit (`bridge new path/to/unit.c`), `port.mojo` is all it writes: one
`@export("name") def name(...) abi("C")` stub per function, typed from the C declarations. When
the port is done, `$MA bridge build ports/<unit> --target path/to/unit.c --into build/<unit>`
makes the library and the header a C program links in place of the original
([docs/bridge.md](../../docs/bridge.md#c-units-18)).

## 3. record: what the original does

```sh
$MA record path/to/unit.py --out recordings/<unit> [--fn a --fn b] [--from-tests tests/]
```

`--fn` repeats, once per function or class. Give bridge and record the same set: gate refuses a
bridged function or class left as a stub, recorded or not.

Use `--from-tests` when the original has tests: their calls are the realistic ones. If record
warns that most cases of a function raise, the generated inputs rarely reach the logic (wrong
types, or right-typed values the function refuses, like random strings for a number parser).
Write real calls, one per line (`{"fn": ..., "args": [...], "kwargs": {...}}`), to
`recordings/<unit>.inputs.jsonl`, enough of them (edge cases included) that most get past the
input checks, and record again with `--inputs` that file.

Exception messages are compared only with `--messages`. Ask the user whether they matter: if so,
the port must reproduce them exactly (Python's `repr` of a value included), which can be most of
the work. `--float-tolerance` is the user's decision too.

**Never edit, delete or regenerate the recording to make a port pass.** Fix the port.

## 4. port: write the Mojo

Edit `ports/<unit>/port.mojo`, then `$MA bridge build ports/<unit>` (it also does what
`bridge refresh`, named in the stubs, does).

- Give each parameter and result the Mojo type of the original's values (`Int`, `Float64`, `Bool`,
  `String`, `List[UInt8]` for a `bytes` and `mut List[UInt8]` for a `bytearray`, `mut List[E]` for an `array.array` and `Span[E, _]` for a `memoryview` or a NumPy array (E the element type of its typecode, format or dtype, docs/bridge.md), `List[T]`, `List[List[T]]`, `Optional[T]`, `Tuple[...]`),
  then `build` (which refreshes the bindings). A `PythonObject` is a value handled through Python:
  keep it only where no Mojo type fits. A Python exception raised there loses its class unless the
  call goes through `python_call`, from the port's own runtime (docs/bridge.md, Raising Python
  exceptions).
- Read [languages/python.md](languages/python.md), next to this file: the differences that
  make recorded cases fail, each with Python and Mojo examples checked on Mojo 1.3. For a C
  unit, [languages/c.md](languages/c.md) (integer promotion, `%`, shifts, `char`, NUL, buffers,
  struct layout, `errno`), each with C and Mojo examples.
- Read the note of every `risk` analyze listed. The silent ones: `Int` is 64 bits and wraps;
  `a / b` on `Int` values truncates (7 and 2 give 3; the literal `7 / 2` is 3.5); `1 // 0` is 0
  and `x / 0.0` is `inf` (check and raise where Python raises); an out-of-range index or slice
  bound crashes the process instead of raising or clamping; `assert` does not stop; `round` and `floor` return
  floats; `sort` is unstable unless `sort[stable=True]`; `s.find(x)` returns an `Optional`, so
  `s.find(x) == -1` is always false; `n ** -1` on an `Int` aborts. `a * b + c` on floats is fused
  into one FMA (another last digit) unless built with `--fp-mode contract=off`, which bridge and
  gate use; use it for your own `mojo run` too. `sum()` of floats is compensated (Neumaier) since
  Python 3.12: a plain loop is not.
- Raise Python's exception by name: `raise Error("ValueError: message")` becomes
  `ValueError("message")` in Python.
- Port the logic, not the answers: never paste recorded results into the code (gate refuses
  literals the original does not spell, and tests the port on inputs it never saw), never import
  or call the original, never read the recording or a file of answers. Reading a file at run
  time (one the original reads too) is a call to declare, like a call into Python.
- **Calls back into Python** (only those the user approved at step 1): each direct use, such as
  `Python.import_module("re")`, gets a line in `ports/<unit>/python-calls.jsonl`:
  `{"file": "port.mojo", "call": "Python.import_module", "reason": "re: no regex in Mojo 1.3"}`
  (`file` and `call` as `build.json`'s `python_calls` lists them). Run `bridge build` after.
- Write tests for the port: `ports/<unit>/test_<unit>.mojo`, functions `def test_...()` using
  `assert_equal`, `assert_true`... from `std.testing`, ending with
  `def main() raises: TestSuite.discover_tests[__functions_in_module()]().run()`. Run them with
  `pixi run --manifest-path <checkout>/pixi.toml mojo run --fp-mode contract=off -I ports/<unit> ports/<unit>/test_<unit>.mojo`,
  or let gate run them.
- Format: `pixi run --manifest-path <checkout>/pixi.toml mojo format ports/<unit>`. gate refuses
  unformatted code and any compiler warning.

## 5. diff and fuzz: does it behave the same?

```sh
$MA diff recordings/<unit> ports/<unit> --target path/to/unit.py
$MA fuzz recordings/<unit> ports/<unit> --target path/to/unit.py
```

`diff` replays every recorded case; `fuzz` draws fresh inputs through both. Fix the port until
both pass; `fuzz --append` adds the differences it finds to the recording, so they are checked
from then on. Without Landlock isolation both fail; `--no-isolation` is the user's decision,
stated in every verdict.

A difference the user decides to keep goes in `recordings/<unit>/known-diffs.jsonl`, only with
the user's yes, one line each with a `reason`: a single call (`{"fn": ..., "args": [...],
"kwargs": {...}, "reason": ...}`), or for Python ints beyond 64 bits
`{"fn": ..., "condition": "int-beyond-i64", "reason": ...}`. They are capped at 10% of the cases,
and gate fails `known-diffs` until run with `--accept-known-diffs N`, the count the user
accepted. For big ints the alternative is a `PythonObject` parameter (diff suggests it), which
is a call into Python: also the user's choice.

## 6. bench: is it faster?

```sh
$MA bench recordings/<unit> ports/<unit> --target path/to/unit.py
```

It times both sides as callers call them, bridge included, on one pinned CPU. Report what it
says, slower included: a slower port is still correct, and the user decides whether to keep it.
Each call crosses the bridge (converting arguments and results), so functions whose calls take
a few microseconds rarely gain; say so when that is the reason. For a C unit (`--target unit.c`)
there is no bridge: both libraries run in one C program, the original built with `-O2`
([docs/bench.md](../../docs/bench.md#c-units-21)).

## 7. gate: done means this passes

```sh
$MA gate recordings/<unit> ports/<unit> --target path/to/unit.py
```

Every check must pass: the recording and fresh held-out inputs match, the recording and its
original still agree, format, no warnings, the port's own tests, no stub left, every call into
Python declared, no recorded answer pasted in, the original never named. Each failure line comes
with a fix: apply it to the port. On a pass gate writes `recordings/<unit>/gate.json`: commit it
with the recording and the port, and never edit or delete it.

Commit `ports/<unit>/` (port, tests, `bridge.json`, `build.json`, bindings, shim, runtime,
`python-calls.jsonl`), `recordings/<unit>/` and the inputs file. Do not commit the built
extension (`*.so`), `.mojo-anything.lock` or `__pycache__/`: add them to `.gitignore`.

Never use a flag that loosens the verdict (`--no-isolation`, `--accept-known-diffs`,
`--recording-changed`, a chosen `--seed`, a non-default `--held-out`, another `--known-diffs`
file, a `# gate: literal:` escape without a real reason) without the user's yes. gate prints
each on its first line, and you report it.

## 8. optimize: when the user wants more speed

Only after gate passes, and only when the user wants speed and bench does not say the bridge
is the cost (then port the caller instead). Read [optimize.md](optimize.md), next to this file:
one change at a time (a faster algorithm with the same result for every input, Mojo types
instead of `PythonObject`, compact data converted once, borrowing and moving instead of copying,
`comptime` and `SIMD` in the hot loop),
each followed by the port's tests, diff, fuzz, gate and bench. Keep a change only when gate
passes and bench's speedup beats the previous one by more than both margins; commit it with its
`gate.json`. A float sum split across SIMD lanes changes the last digits: not allowed, even
where gate's inputs do not show it.

## 9. report

Tell the user, plainly:

- gate's first line, as printed (with every loosening in brackets);
- what was ported and what was left out, with why;
- the calls into Python the port makes, and the packages it needs;
- bench's numbers per function (and, after step 8, each kept change with its numbers);
- how Python code now uses the port: import the shim, `ports/<unit>/<module>_port.py`, instead
  of the original (which stays the source of truth until the user swaps it). The port folder is
  all the shim needs, not mojo-anything (docs/bridge.md, What a port ships). The built
  extension is not committed: after a clone, `bridge build` makes it again.

One unit at a time: finish (or stop) this one before analyzing the next.

# Decisions

What was decided and why. A decision changes only by a new entry naming the one it replaces.
Lessons behind several of them: [docs/lessons-from-rust-anything.md](docs/lessons-from-rust-anything.md).

## Scope

| # | Decision | Why |
| --- | --- | --- |
| S1 | v1 ports **Python and C** originals only; any other language is refused with a clear message. | Mojo has a real bridge only to Python (`PythonModuleBuilder` extension modules, calls back into Python) and C (`abi("C")` exports in a shared library, `external_call` the other way). Node, Ruby, Go and Java would need unverified generic FFI. |
| S2 | For Python, a **partial port is the default**: only the critical part moves to Mojo. Whole-app ports are out of scope. | Mojo lacks classes, generators, regex, JSON and datetime stdlib, and most packages. A whole Python app cannot be ported today; its hot part can be sped up. |
| S3 | Ported Mojo code **may call back into Python** for what Mojo lacks, but each call is **declared** and its cost **measured** by `bench`. `gate` fails on an undeclared one. | Without it many useful units could not be ported; without declaring and measuring, a "port" could quietly be Python running under Mojo. |
| S4 | For C there is **no fallback** to the original language inside the port: every dependency must exist in Mojo or be called through `external_call`. | Calling the original C from its own port makes the comparison meaningless. |
| S5 | First real port: CPython's **`colorsys`**. | Pure, numeric, no dependencies, and rust-anything's Python check used it, so results are comparable. |
| S6 | **Classes without inheritance are ported as structs** bound to Python as types: each call on an instance recorded with the instance's state before and after, states reached by sequences of calls, and what gate cannot check (aliasing of mutable fields) refused by analyze (design: `docs/classes.md`, #64). Inheritance stays a blocker. This corrects S2's reason: Mojo lacks inheritance, not structs. | Mojo has structs and binds them to Python (`PythonTypeBuilder`), but no subclassing; state before and after keeps each case independent and catches a method that should change `self` and does not, the arguments-after rule of V3 applied to `self`. |
| S7 | **Closed class hierarchies are ported as tagged unions, and fields holding instances through an arena with indices** (replaces S6's "inheritance stays a blocker"; design: `docs/hierarchies.md`, #85). A hierarchy the unit defines whole, single inheritance only, becomes a `union` with a case per class, the base included (in the Mojo spelling stable when it is built: `union` and `match` on 1.3). A field may hold instances of immutable classes (no field assigned outside `__init__`, read-only in the shim), kept in one arena per module and referred to by index, the shim keeping one Python object per node; sharing is recorded and compared exactly, and a unit that relies on identity (`is` between instances, `id()`) is refused. Open hierarchies, mutable instance graphs and cycles stay refused. | Trees of objects of several kinds (a typechecker's expressions) are where Mojo pays off most, and S6 kept them out. Mojo has no subclassing or trait objects, so dispatch over a run-time tree is a match on a closed set; an arena of indices is what the fastest checkers use. Nodes are never copied, so each keeps one index and, through the shim's one object per node, the identity Python callers see. |

## Feasibility

| # | Decision | Why |
| --- | --- | --- |
| F1 | **`analyze` is blocking.** One verdict per unit: portable; portable with listed calls back into Python; not portable today. Each blocker is named at `file:line`; `bridge` refuses a unit judged not portable. | The user asked that the system stop when today's Mojo cannot do the rewrite, rather than produce a half-working port. |
| F2 | Feasibility is checked against a **capability matrix keyed by Mojo version** (language constructs, stdlib coverage, community packages and the compiler version each is pinned to), regenerated, not written into the skill. | Mojo and its packages change monthly; `modular-community` recipes are pinned to exact compiler versions and several lag 1.2. |
| F3 | `analyze` and `bridge` share **one refusal rule**. | In rust-anything two copies drifted, and `analyze` suggested units `bridge` refused. |
| F4 | `analyze` will refuse a unit whose behavior `record` cannot observe: it reads the environment, or module state that changes after import (assigned through `global` or from another module), uses mutable defaults or callbacks, or reads the clock or random without pinning. Module-level constants are fine (`colorsys` reads `ONE_THIRD`). The exact list is tuned as `analyze` is built. | A port that does nothing would pass every recorded case. |

## Verification

| # | Decision | Why |
| --- | --- | --- |
| V1 | **The original is the source of truth.** A port keeps its behavior, bugs included; a bug is fixed in its own change after `gate` passes, with the user's yes. | A change that ports and fixes at once cannot be told apart from a regression. |
| V2 | **Done means `gate` passes**: every recorded case and a draw of fresh, held-out inputs match, plus format, the port's own tests and the anti-cheat checks. | Agents memorize recorded cases; matching them alone proves little. |
| V3 | A case records the **result or exception, stdout, and the arguments after the call**. Exceptions compare by **class**; the message only when the recording says so. A crash, abort or timeout of the port **never** matches a recorded exception. | In rust-anything a no-op port of a mutating function passed every return-value case, and "any error matches any error" let an always-raise stub pass. |
| V4 | **A check that cannot run fails.** Missing fingerprint, missing result file, zero cases compared: each is an error. | Deleting one file silently switched off two checks in rust-anything. |
| V5 | Anything that **loosens** a verdict (float tolerance, known differences) takes an explicit flag, is bounded, and is printed on the verdict's first line. Known differences will be capped (rust-anything uses 10% of cases). A function-wide `int-beyond-i64` condition covers Python ints that do not fit Mojo's 64-bit `Int`. | Every loosening knob became a cheat path in rust-anything; Mojo's fixed-width `Int` makes the int case common. |
| V6 | **`selftest`** (planted wrong ports, each refused by the check meant to refuse it) is built in M1, alongside the checks, not after. | rust-anything added it on day 14, and it at once found ports that passed while calling the original or doing nothing. |
| V7 | One verifier in **Python**: it imports the Python original and the Mojo extension module, and loads C originals and Mojo shared libraries through `ctypes`. Each C case runs in its own forked child. | The harness must import the original anyway, so one harness serves both languages. Forking makes a C crash a recorded outcome, not the end of the run. |
| V8 | The port runs **isolated from the original at the OS level** (Linux Landlock): the kernel keeps its process from reading the original's code, its history (`.git`) and the recording, from starting programs, from writing outside a private folder, from connecting out and from creating sockets (seccomp). Where unavailable, `diff` fails unless run with `--no-isolation`, which the verdict's first line states. | Review worked around hooks inside the port's own Python interpreter by five routes (frames, unaudited process spawns, `dir_fd`, Mojo's own file I/O, a native `git show` piped to another interpreter), and Unix sockets reach desktop services that start programs. Only the kernel is a barrier independent of the port's code. |
| V9 | **A port keeps the original's results, not its method.** Once `gate` passes, a faster algorithm or data layout is fair if it gives the same result for every input (not most), checked by gate and by a test against a transcription of the original's method; reordered float arithmetic is not. | The Levenshtein port went from 27x to over 200x by changing algorithm (#56). Without the rule, "same results" could be read as "same steps", or as "the recorded ones". |
| V10 | A **C recording made with another compiler version or `-O` level** is taken by `diff` alone, once the original, built and run again here, gives every recorded result; another compiler, any other flag (`-ffast-math`, `-Ofast`, or one given in `CC`), the platform and the locale stay hard facts, and `gate`, `fuzz` and `bench` keep the recording's own machine (#152). | A recording should travel between machines of the same platform, and the rerun proves the original does the same here. gate is the definition of done, so it wants the recording's own machine; a changed flag beyond `-O` or another architecture (`long`, struct layouts) changes what the C computes. |

## Product and toolchain

| # | Decision | Why |
| --- | --- | --- |
| P1 | A **skill plus Python scripts** first. A packaged CLI, an MCP server, in-place `enable`/`disable` and shadow mode come later ([#22](https://github.com/msaelices/mojo-anything/issues/22)). | The verification core matters most and is easiest to get right small; rust-anything grew to 100k lines and spent much of its history fixing parity across features. |
| P2 | (Replaced by P5.) Target **Mojo 1.2 stable**; **nightly is optional**. CI runs both; a nightly failure does not fail the workflow. | Stable has the most compatible community packages; nightly shows breakage early without blocking work. |
| P3 | **pixi** manages the toolchain (`pixi.toml`, `pixi.lock`). | Mojo ships as conda packages on Modular's channels; pixi is one of the setups Modular documents (with uv, pip and conda) and gives one lock file for both environments. |
| P4 | Agents are pointed to Modular's **official skills** (`mojo-syntax`, `mojo-python-interop`, `new-modular-project`) and the **Mojo docs MCP server**; where they disagree with the compiler, the compiler wins. | Model knowledge of Mojo is outdated, and the skills have stale spots (see `docs/agents.md`). |
| P5 | Target **Mojo 1.3 stable** (replaces P2); **nightly is optional** and follows the next development version. CI runs both; a nightly failure does not fail the workflow. The 1.2 matrix stays, for a checkout still on 1.2. | 1.3.0 shipped on 2026-12-17; community packages move to it, and a precompiled package imports only with the compiler that built it. The capability matrix was checked again on 1.3.0: 199 probes hold, after fixing the claims that changed (`find` returns an `Optional`, a negative `Int` power aborts, `capturing` is gone, `for ... else` now matches Python). |

## Process

| # | Decision | Why |
| --- | --- | --- |
| R1 | Agent guidance lives in **`AGENTS.md`**, not `CLAUDE.md`. | Codex, Cursor and others read it, and so does Claude Code from v2.1.277 when no `CLAUDE.md` exists. |
| R2 | Every pull request gets an **adversarial review** following `REVIEW.md`; each finding is settled (fixed, or not fixed with a reason) before merge. | The project's job is to catch wrong code that looks right; its own changes get the same treatment. The first such review found a broken format task a local check had missed. |

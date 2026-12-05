# mojo-anything

**Port the slow part of your Python code to [Mojo](https://mojolang.org/), and prove the port
behaves exactly like the original.**

You ask your coding agent to port a function, a module or a hot loop. The mojo-anything skill takes
it from there:

1. It checks whether today's Mojo can port the code at all.
2. It records what the original does.
3. It writes the Mojo port.
4. It does not call the port done until it matches the original on every recorded case and on fresh
   inputs it has never seen.

Your Python callers call the same functions with the same signatures, through a generated shim that
replaces the import. The original stays the source of truth, bugs included.

```
levenshtein_distance   original 387 µs   port 1.83 µs   212x faster   gate: PASS, no loosening
```

That is [TheAlgorithms' Levenshtein distance](demo/levenshtein/README.md), ported unchanged in
behavior: 5x faster on 6-letter words, 350x on 100-letter words, 1300x on 400-letter words.

## Quick start

In Claude Code:

```sh
/plugin marketplace add msaelices/mojo-anything
/plugin install mojo-anything@mojo-anything
```

The plugin carries the skill, the tooling and the Mojo docs MCP server. Then ask:

> Port `text_utils.py` to Mojo.

Codex, Cursor, Gemini CLI and other agents install the skill, which asks before cloning the tooling:

```sh
npx skills add msaelices/mojo-anything --skill mojo-anything
```

You need Linux x86-64 or macOS 15+ on Apple silicon (Windows through WSL2), and
[pixi](https://pixi.sh). The first run installs Mojo 1.2.

## How it works

```
analyze ──> bridge ──> record ──> port ──> diff ──> fuzz ──> bench ──> gate ──> optimize
feasible?   bindings   what the   the      every    fresh    faster,   done     faster still,
stops if    and stubs  original   agent    recorded inputs   bridge    means    gate passing
not                    does       writes   case     on both  included  this     after each step
```

- **`analyze`** says, before anything is written, whether the unit can be ported, and with which
  calls back into Python for what Mojo lacks (each one approved by you, declared, and timed by
  `bench` with the rest). With `--speed`, it times the functions and warns when one does too little
  work per call to gain from Mojo.
- **`record`** runs the original on generated edge cases, on your own inputs and on the calls its
  tests make. It keeps the result or exception, what it printed, and the arguments after the call.
- **`diff`** replays every recorded case through the port. **`fuzz`** draws fresh inputs through
  both. **`bench`** times both as Python calls them, bridge included.
- **`gate`** is the definition of done. Every check must pass, and it writes a baseline you commit.

## Why you can trust a port

An agent that only has to pass tests will find ways around them, so `gate` closes those ways:

- **Inputs it never saw.** gate tests the port on held-out inputs, fresh ones and recorded calls
  with one argument changed, so memorizing the recorded cases does not pass.
- **No answers pasted in.** It refuses recorded results spelled in the port that the original never
  spells, any mention of the original or the recording, a stub left in place, and a port's tests
  weakened since the last pass.
- **Isolated by the kernel.** The port runs under Linux Landlock and seccomp: it cannot read the
  original or its git history, start programs or open sockets. Where that is not available (macOS),
  the checks run only with `--no-isolation`, which the verdict states.
- **Exact comparison.** No float tolerance by default, and `1` differs from `1.0`. Every loosening,
  such as accepted differences or a tolerance, needs the user's yes and is printed on the verdict's
  first line.
- **Checked checks.** `selftest` plants wrong ports, and each must be refused by the check meant to
  refuse it.
- **Traps, written down.** A capability matrix and a traps guide list the differences that make a
  port wrong without an error: 64-bit `Int`, Python's rounding and division, fused multiply-add,
  UTF-8 strings. Each one is checked against the compiler.

## What ports well

Mojo is young, and `analyze` says no rather than letting the agent work around a gap. Only
module-level functions are ported (classes stay in Python); Mojo has no generators, no regex, JSON
or datetime in its standard library, a 64-bit `Int` and few packages.

The gain comes from work per call. Every call crosses a bridge between Python and Mojo, about a
microsecond for a few arguments (less for scalars). Levenshtein gained 5x on 7 µs calls and 63x to
1300x on calls of 0.1 to 23 ms. A function that does a few arithmetic operations per call gets
slower: the colorsys port matched exactly and ran at 0.63x to 0.84x, and is now kept as a
[regression fixture](tests/fixtures/colorsys/WRITEUP.md). For such a function, port its caller.

## Status

Early, and for Python units. The tooling, the feasibility check, the skill and its optimization step
work, with two real ports so far: one kept as a demo, one as a regression fixture. C originals,
ported with a C ABI so C callers keep working, come next. Other languages are refused: Mojo has no
real bridge to them today. See the
[milestones](https://github.com/msaelices/mojo-anything/milestones).

## Running the tools by hand

Every tool runs from your project through a checkout: `path/to/mojo-anything/bin/mojo-anything
analyze path/to/unit.py`. The docs in [docs/](docs/) cover each one. To work on this repo:

```sh
pixi install            # Mojo 1.2 (stable, the target)
pixi run test           # the test suite
pixi install -e nightly # optional: latest Mojo nightly
pixi run -e nightly test
```

Agents working on this repo or on ports: see [AGENTS.md](AGENTS.md) and
[docs/agents.md](docs/agents.md) (Modular's Mojo skills and the docs MCP server).

## Layout

| Path | What lives there |
| --- | --- |
| `skills/mojo-anything/` | The skill: the workflow, when to stop, the traps guide (`languages/python.md`), the optimization guide (`optimize.md`) |
| `bin/mojo-anything` | Runs any tool from another folder |
| `.claude-plugin/` | The Claude Code plugin marketplace |
| `mojo_anything/` | The tooling: `analyze`, `bridge`, `record`, `diff`, `fuzz`, `bench`, `gate`, `selftest`, the capability matrix |
| `demo/` | Real ports chosen for speed, with recordings and write-ups |
| `docs/` | One page per tool, the recording format, the capability matrix, lessons from rust-anything |
| `tests/`, `smoke/`, `scripts/` | Tooling tests (pytest), toolchain smoke tests, maintenance scripts |
| `DECISIONS.md` | Decisions taken and why |
| `AGENTS.md`, `REVIEW.md` | Guidance for coding agents, and how to review a pull request |

## Prior art

Modelled on [rust-anything](https://github.com/erkamyaman/rust-anything), which does the same for
Rust across many languages. What its history taught us is in
[docs/lessons-from-rust-anything.md](docs/lessons-from-rust-anything.md).

## License

MIT. See [LICENSE](LICENSE).

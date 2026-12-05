# mojo-anything

Rewrite the slow part of a Python or C codebase in [Mojo](https://mojolang.org/), one unit at a
time, and check that it still behaves exactly like the original.

The original stays the source of truth. The tooling records what it returns, raises and prints on
edge cases, on your own inputs and on the calls its own tests make; a port is done only when every recorded case and a batch of
fresh inputs match, and the anti-cheat checks pass. An agent skill drives the loop.

> **Status:** early. The verification tooling, the feasibility check and the skill work for
> Python units; real ports and C come next. See the
> [milestones](https://github.com/msaelices/mojo-anything/milestones).

## Scope

- **Python originals**: the critical part moves to Mojo and the rest stays in Python. Ported code
  may call back into Python for what Mojo lacks, but each such call is declared and measured.
- **C originals**: the port is exported with a C ABI so C callers keep working.
- **Nothing else.** Mojo has no real bridge to other languages today, and the tool refuses them.

Mojo and its ecosystem are young: no classes or inheritance, no generators, no regex, JSON or
datetime in the standard library, 64-bit `Int`, few packages. Before any port, a feasibility check
says whether the unit can be ported with the installed Mojo, and stops when it cannot.

## The loop

```
analyze ──> bridge ──> record ──> port ──> diff ──> fuzz ──> bench ──> gate
feasible?   bindings   what the   the      every    fresh    faster,   done means
blocks if   and stubs  original   agent    recorded inputs   bridge    this passes
not                    does       writes   case     on both  included
```

## Setup

Requires Linux on x86-64 or macOS 15+ on Apple silicon (Mojo does not run natively on Windows; use
WSL2), and [pixi](https://pixi.sh).

```sh
pixi install            # Mojo 1.2 (stable, the target)
pixi run test           # smoke tests: a Mojo TestSuite and a Mojo-built Python extension
pixi install -e nightly # optional: latest Mojo nightly
pixi run -e nightly test
```

## Use it

Install the skill, then ask your agent to port a unit ("port `slugify.py` to Mojo"):

```sh
# Claude Code: the plugin carries the skill, the tooling and the Mojo docs MCP server
/plugin marketplace add msaelices/mojo-anything
/plugin install mojo-anything@mojo-anything

# Other agents (Codex, Cursor, Gemini CLI, ...): the skill; it asks to clone the tooling
npx skills add msaelices/mojo-anything --skill mojo-anything
```

Every tool also runs by hand from your project, through this checkout:
`path/to/mojo-anything/bin/mojo-anything analyze path/to/unit.py`.

For agents working on this repo or on ports, see [docs/agents.md](docs/agents.md): Modular's
official Mojo skills and the Mojo docs MCP server.

## Layout

Planned; directories marked *(planned)* do not exist yet.

| Path | What lives there |
| --- | --- |
| `skills/mojo-anything/` | The agent skill: the workflow, when to stop, the Python-to-Mojo traps guide (`languages/python.md`) and how to make a passing port faster (`optimize.md`) |
| `bin/mojo-anything` | Runs any tool from another folder: `mojo-anything analyze unit.py` |
| `.claude-plugin/` | The Claude Code plugin marketplace (the skill plus this checkout's tooling) |
| `mojo_anything/` | The Python tooling. Today: the recording format (`cases.py`), `record`, `bridge`, `diff`, `fuzz`, `bench`, `gate`, `selftest`, the capability matrix (`capabilities.py`, `capabilities/`) and `analyze` |
| `tests/` | Tests for the tooling (pytest) |
| `smoke/` | Toolchain smoke tests |
| `scripts/` | Repo maintenance scripts (`format_mojo.py`) |
| `demo/` | Real ports chosen for speed, kept with their recordings and write-ups: TheAlgorithms' Levenshtein distance (`demo/levenshtein/README.md`). The colorsys port (#16) is a regression fixture in `tests/fixtures/colorsys` |
| `docs/` | Agent setup, the recording format, `record`, `bridge`, `diff`, `fuzz`, `bench`, `gate`, `selftest`, the capability matrix, `analyze`, lessons from rust-anything; later guides |
| `DECISIONS.md` | Decisions taken and why |
| `AGENTS.md`, `REVIEW.md` | Guidance for coding agents, and how to review a pull request |

## Prior art

Modelled on [rust-anything](https://github.com/erkamyaman/rust-anything), which does the same for
Rust across many languages. What we learned from its history is in
[docs/lessons-from-rust-anything.md](docs/lessons-from-rust-anything.md).

## License

MIT. See [LICENSE](LICENSE).

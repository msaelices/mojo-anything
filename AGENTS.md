# AGENTS.md

Guidance for coding agents (Claude Code, Codex, Cursor, Gemini CLI, ...) working in this repository.

## What this is

A skill plus Python tooling that helps an agent rewrite Python and C units in Mojo, verified
against the original: analyze (blocking feasibility check), bridge, record, port, diff, fuzz,
bench, gate. Scope and layout: `README.md`. Agent setup (Modular's skills, docs MCP, their stale
spots): `docs/agents.md`. Decisions and why: `DECISIONS.md` (read before changing scope or
verification rules). Lessons from rust-anything: `docs/lessons-from-rust-anything.md`. Planned
work: GitHub issues by milestone (M0 to M3).

## Commands

All tools come from pixi; run everything through it.

```sh
pixi install                       # default env: Mojo 1.3.0 (the target)
pixi run test                      # all tests (pytest)
pixi run pytest tests/test_smoke.py::test_mojo_extension_module_imports   # one test
pixi run -e nightly test           # same on the latest Mojo nightly (optional, non-blocking in CI)
pixi run format                    # mojo format on every tracked .mojo file; CI fails on a diff
pixi run mojo run path/to/test_x.mojo   # a Mojo test file
pixi run python -m mojo_anything.record path/to/unit.py --out DIR   # record a unit (docs/record.md)
pixi run python -m mojo_anything.bridge new path/to/unit.py --out PORT_DIR   # stubs + bindings (docs/bridge.md)
pixi run python -m mojo_anything.bridge build PORT_DIR
pixi run python -m mojo_anything.bridge build PORT_DIR --target unit.c --into DIR   # a C port: lib + header (docs/bridge.md)
pixi run python -m mojo_anything.diff REC_DIR PORT_DIR --target path/to/unit.py   # port vs recording (docs/diff.md)
pixi run python -m mojo_anything.fuzz REC_DIR PORT_DIR --target path/to/unit.py   # fresh inputs through both (docs/fuzz.md)
pixi run python -m mojo_anything.bench REC_DIR PORT_DIR --target path/to/unit.py   # original vs port timing (docs/bench.md)
pixi run python -m mojo_anything.gate REC_DIR PORT_DIR --target path/to/unit.py   # the definition of done (docs/gate.md)
pixi run selftest                  # planted wrong ports must be refused (docs/selftest.md)
bin/mojo-anything analyze path/to/unit.py   # any tool, from any folder (what the skill runs)
pixi run python -m mojo_anything.capabilities [check|packages|source]   # what this Mojo can do, checked (docs/capabilities.md)
pixi run python -m mojo_anything.analyze path/to/unit.py [--fn NAME] [--json]   # can it be ported today? (docs/analyze.md)
```

- There is no `mojo test`: a Mojo test file ends with
  `def main() raises: TestSuite.discover_tests[__functions_in_module()]().run()` and runs with
  `mojo run`.
- `mojo format` has no check mode; CI runs it and then `git diff --exit-code`.
- A Python extension module is built with `mojo build x.mojo --emit shared-lib -o x.so` and must
  not define `main()`.

## Writing Mojo

Target Mojo 1.3. Model knowledge of Mojo is outdated: load the `mojo-syntax` skill (and
`mojo-python-interop` for bindings) before writing Mojo, and check anything version-sensitive
against the `mojo-docs` MCP server. When a skill and the compiler disagree, the compiler wins.
Before porting, read the notes in the capability matrix (`docs/capabilities.md`): the
compiler-checked traps a port meets without an error.

## Reviewing a pull request

Follow `REVIEW.md`: review adversarially, run what the change touches, and rank findings, each
with evidence and a concrete fix.

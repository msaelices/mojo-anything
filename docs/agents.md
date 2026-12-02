# Setting up an agent

Language models know an older Mojo: `fn`, `inout`, `owned`, `alias`, `@value` and imports without
`std.` no longer compile on Mojo 1.2. Give the agent Modular's skills and the docs server before
it writes any Mojo.

## Modular's official skills

Repository: [modular/skills](https://github.com/modular/skills) (Apache-2.0 with LLVM exceptions).

```sh
# Claude Code
/plugin marketplace add modular/skills
/plugin install mojo-skills@modular

# Other agents (Codex, Cursor, Gemini CLI, ...)
npx skills add modular/skills --skill mojo-syntax --skill mojo-python-interop --skill new-modular-project
```

| Skill | Use here |
| --- | --- |
| `mojo-syntax` | Always. Corrects outdated syntax: `def` only, `mut`/`var`, explicit `raises`, `comptime`, `std.` imports, copies |
| `mojo-python-interop` | Python ports: `PythonModuleBuilder`, `PyInit_<name>`, conversions, calling Python from Mojo |
| `new-modular-project` | Project setup with pixi |
| `mojo-gpu-fundamentals` | Not needed for now |

### Known stale spots (checked against Mojo 1.2.0)

The skills are not versioned per Mojo release. Where they disagree with the installed compiler,
the compiler and the docs win.

- `mojo-python-interop` says `def_function` takes at most 6 arguments; the limit was removed in
  Mojo 1.1.
- `mojo-python-interop` says Mojo has no lambda syntax; `mojo-syntax` documents `lambda`.
- `mojo-python-interop` uses `MutAnyOrigin` in examples, which `mojo-syntax` tells you to avoid.
- `new-modular-project` names 1.0.0 as the stable release; it is 1.2.0.

## Mojo docs

- MCP server, indexing stable and nightly docs:
  `claude mcp add --transport http mojo-docs https://mojo-mcp.modular.com/mcp/`
  (this repo's `.mcp.json` already declares it for Claude Code).
- Plain text for any agent: <https://mojolang.org/llms.txt>, with `llms-stdlib.txt`,
  `llms-manual.txt`, `llms-reference.txt` and `llms-full.txt`. Any docs page is available as
  Markdown by appending `.md` to its URL.

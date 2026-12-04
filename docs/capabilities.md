# The capability matrix

What the installed Mojo can and cannot do, as facts checked against the compiler, so that
feasibility (`analyze`, the skill) is decided by facts rather than memory (DECISIONS.md F2).

```sh
pixi run python -m mojo_anything.capabilities              # the matrix for the installed Mojo
pixi run python -m mojo_anything.capabilities check        # run every probe on the installed compiler
pixi run python -m mojo_anything.capabilities packages     # community packages, and which lag the compiler
pixi run python -m mojo_anything.capabilities packages --write   # ... stored in the matrix
```

One file per Mojo minor version: `mojo_anything/capabilities/mojo-1.2.json`.

## What it holds

| Part | Entries | Status |
| --- | --- | --- |
| `language` | Python constructs (`class`, generators, f-strings, `/` on ints, `for ... else`, ...) | `supported`: works as in Python; `trap`: a Mojo form exists but is spelled or behaves differently (the note says how); `unsupported`: no Mojo form (the note gives the usual rewrite) |
| `stdlib` | Python modules | `partial`: the Mojo modules (`mojo`) that cover part of it, and which part; `missing`: no Mojo module, with community packages that may cover it (`community`, by name: check them) |
| `packages` | every package of the [modular-community](https://repo.prefix.dev/modular-community) channel | `installs` (the newest version that installs with the matrix's compiler), `lags` (builds pin a compiler, none this one), `unpinned` (no build says which compiler it needs) |

The traps are the ones a port meets without an error: `Int` wraps at 64 bits (`2 ** 100` is 0),
`7 / 2` is 3, `1 // 0` is 0, `assert` does not stop, an index out of range crashes the process
instead of raising, `for ... else` over `range(n)` never runs its `else`, `2.0 ** 0.5` is not
correctly rounded, `round(2.675, 2)` is 2.68. Read the matrix's notes before porting.

## Probes

Every language and stdlib claim carries probes: small Mojo programs, each stating that it builds
and prints a given output (or crashes), or that the compiler refuses it with a given error.
`check` builds and runs them all on the installed compiler (about two minutes) and names each
that does not do what the matrix says; `--only ID` runs one entry's. The test suite runs them on
Mojo 1.2.

A claim without a probe is not accepted (`schema_problems`): writing the matrix found one wrong
claim at once (`std.os.path` has no `splitext`).

## Packages

`packages` reads both channels' indexes, `noarch` and `linux-64`. A build installs with a
compiler when every pin admits it:

- its own pin on `mojo-compiler`;
- pins on Modular's packages that stand for a compiler (`modular`, `mojo`, `max`, `max-core`), resolved
  through Modular's channel to the compiler each installs (`max 26.7` needs `max-core 26.7`,
  which needs `mojo-compiler 1.2.0`);
- pins on other community packages, which must install themselves.

The report lists the packages that lag, with what their newest build needs, and those that
install only in an older version. On 2026-12-04, 41 of the channel's 90 packages lagged Mojo
1.2.0, among them `lightbug_http`, `mojo-net` and `morrow`.

## A new Mojo version

Copy the newest matrix to `mojo-<major>.<minor>.json`, set `mojo`, `compiler` and
`verified_with`, and run `check` under the new compiler: each probe that fails is a claim that
changed. Fix the entry (status, note, probe), then `packages --write`. Without a matrix for the
installed compiler, the tool says so and stops.

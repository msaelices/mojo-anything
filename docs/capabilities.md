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
| `language` | Python constructs (`class`, generators, f-strings, `/` on ints, `for ... else`, ...) | `supported`: works as in Python; `trap`: a Mojo form exists but is spelled or behaves differently (the note says how); `unsupported`: no Mojo form (the note gives the usual rewrite, and `fallback` what a port does: `rewrite` it, call back into `python`, or `none`, which blocks the port in `analyze`) |
| `stdlib` | Python modules | `partial`: the Mojo modules (`mojo`) that cover part of it, and which part; `missing`: no Mojo module, with community packages that may cover it (`community`, by name: check them), and `fallback: rewrite` where the note gives an easy rewrite (`analyze` then reports a risk, not a call into Python) |
| `packages` | every package of the [modular-community](https://repo.prefix.dev/modular-community) channel | `imports` (the newest version that can be imported with the matrix's compiler), `lags` (no build can), `unknown` (nothing tells; `why` says what is missing) |

The traps are the ones a port meets without an error: `Int` wraps at 64 bits (`2 ** 100` is 0),
`a / b` on `Int` values truncates (7 and 2 give 3), `1 // 0` is 0, `assert` does not stop, an index or slice bound out of range
(`xs[-2:]`, `xs[1:100]`) crashes the process instead of raising or clamping, `for ... else` over
`range(n)` never runs its `else`, `sort` is not stable by default, `floor` and `round` return
floats, `2.0 ** 0.5` is not correctly rounded, `round(2.675, 2)` is 2.68. Read the matrix's notes
before porting.

## Probes

Every language and stdlib claim carries probes: small Mojo programs, each stating that it builds
and prints a given output, that it crashes (killed by a signal, printing a given message: not an
exit code the program chose), or that the compiler refuses it with a given error on a given line
(an error the compiler reports at that line, or for a failed instantiation at a call it expands
there, must carry that text among its notes, so a slip elsewhere in the probe cannot pass for the
refusal it claims).
`check` builds and runs them all on the installed compiler (about two minutes) and names each
that does not do what the matrix says; `--only ID` runs one entry's. The test suite runs them on
Mojo 1.2.

A claim without a probe is not accepted (`schema_problems`): writing the matrix found one wrong
claim at once (`std.os.path` has no `splitext`).

## Packages

`packages` reads both channels' indexes, `noarch` and `linux-64`. A build can be imported with a
compiler when:

- its pins admit the compiler: its own pin on `mojo-compiler`; pins on Modular's packages that
  stand for a compiler (`modular`, `mojo`, `max`, `max-core`), resolved through Modular's channel
  to the compiler each installs with (`max 26.7` needs `max-core 26.7`, which needs
  `mojo-compiler 1.2.0`); pins on other community packages, which must import themselves;
- and its precompiled Mojo (`.mojoc`, `.mojopkg`) was built by that compiler. Mojo refuses to
  import a precompiled file from another version (`... is older than compiler version 1.2.0`),
  and many packages pin a whole range (`>=1.0.0,<2.0a0`) while shipping files built by 1.0:
  they install with 1.2 and cannot be imported. `packages` downloads the candidate builds
  (cached in `~/.cache/mojo-anything/conda`, checked against the channel's sha256) and reads the
  compiler version in each file's header.

A build that ships no precompiled Mojo, whose header cannot be read, or that pins no compiler
version, is `unknown`, as is one that needs such a package. The report lists the packages that lag, with why, those that import only in
an older version, and the unknown ones. On 2026-12-04, with Mojo 1.2.0: 32 of the channel's 90
packages import, 55 lag (among them `emberjson`, `mojo-regex`, `mojo_datetime`, `crypto`,
`lightbug_http`, `mojo-net`, `morrow`), 3 are unknown. With saved indexes
(`--community-index`, `--modular-index`) nothing is downloaded, so what the pins admit stays
unknown, and `--write` refuses them. The summary shows each `community` candidate of a missing module with its status.

## A new Mojo version

Copy the newest matrix to `mojo-<major>.<minor>.json`, set `mojo`, `compiler` and
`verified_with`, and run `check` under the new compiler: each probe that fails is a claim that
changed. Fix the entry (status, note, probe), then `packages --write`. Without a matrix for the
installed compiler, the tool says so and stops.

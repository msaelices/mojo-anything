# The capability matrix

What the installed Mojo can and cannot do, checked against the compiler, so feasibility
(`analyze`, the skill) is decided by facts, not memory (DECISIONS.md F2).

```sh
pixi run python -m mojo_anything.capabilities              # the matrix for the installed Mojo
pixi run python -m mojo_anything.capabilities check        # run every probe on the installed compiler
pixi run python -m mojo_anything.capabilities packages     # community packages, and which lag the compiler
pixi run python -m mojo_anything.capabilities packages --write   # ... stored in the matrix
pixi run python -m mojo_anything.capabilities source [NAME] [--yes]   # a lagging package, built from its pinned source
```

One file per Mojo minor version: `mojo_anything/capabilities/mojo-1.3.json` (the target), `mojo-1.2.json`.

## What it holds

| Part | Entries | Status |
| --- | --- | --- |
| `language` | Python constructs (`class`, generators, f-strings, `/` on ints, `for ... else`, ...) | `supported`: works as in Python; `trap`: a Mojo form exists but is spelled or behaves differently (the note says how); `unsupported`: no Mojo form (the note gives the usual rewrite; `fallback` says what a port does: `rewrite`, call back into `python`, or `none`, which blocks the port in `analyze`) |
| `stdlib` | Python modules | `partial`: the Mojo modules (`mojo`) covering part of it, and which part; `missing`: no Mojo module, with community packages that may cover it (`community`, by name: check them), and `fallback: rewrite` where the note gives an easy rewrite (`analyze` then reports a risk, not a call into Python) |
| `packages` | every package of the [modular-community](https://repo.prefix.dev/modular-community) channel | `imports` (newest version importable with the matrix's compiler), `lags` (no build can), `unknown` (nothing tells; `why` says what is missing) |
| `sources` | lagging packages that build from their source with the matrix's compiler | a pinned commit, the license checked, the package folder, the other sources it needs, the date it was checked (below) |

The traps are those a port meets without an error: `Int` wraps at 64 bits (`2 ** 100` is 0),
`n ** -1` on an `Int` value aborts the process (the literal `2 ** -1` is 0.5), `a / b` on `Int`
values truncates (7 and 2 give 3), `1 // 0` is 0, `assert` does not stop, an index or slice bound
out of range (`xs[-2:]`, `xs[1:100]`) crashes the process instead of raising or clamping,
`s.find(x)` returns an `Optional`, so `s.find(x) == -1` is always false, `sort` is not stable by
default, `floor` and `round` return floats, `x ** y` on floats is not correctly rounded
(`3.7 ** 2.3` is 1 ulp off), `round(2.675, 2)` is 2.68, `a * b + c` on floats is fused into one
FMA unless built with `--fp-mode contract=off`, and a loop does not add floats the way `sum()`
does (compensated since Python 3.12). Read the matrix's notes before porting.

## Probes

Every language and stdlib claim carries probes: small Mojo programs, each stating one of:

- it builds and prints a given output;
- it crashes (killed by a signal, printing a given message: not an exit code the program chose);
- the compiler refuses it with a given error on a given line (the error reported at that line,
  or for a failed instantiation at a call it expands there, must carry that text among its
  notes, so a slip elsewhere in the probe cannot pass for the claimed refusal).

`check` builds and runs them all on the installed compiler (about two minutes) and names each
that does not do what the matrix says; `--only ID` runs one entry's. The test suite runs them on
Mojo 1.3.

A claim without a probe is refused (`schema_problems`): writing the matrix caught one wrong
claim at once (`std.os.path` has no `splitext`).

## Packages

`packages` reads both channels' indexes, `noarch` and `linux-64`. A build can be imported with a
compiler when:

- its pins admit the compiler: its own pin on `mojo-compiler`; pins on Modular's packages that
  stand for a compiler (`modular`, `mojo`, `max`, `max-core`), resolved through Modular's channel
  to the compiler each installs with (`max 26.7` needs `max-core 26.7`, which needs
  `mojo-compiler 1.2.0`); pins on other community packages, which must import themselves;
- and its precompiled Mojo (`.mojoc`, `.mojopkg`) was built by that compiler. Mojo refuses a
  precompiled file from another version (`... is older than compiler version 1.2.0`), and many
  packages pin a range (`>=1.0.0,<2.0a0`) while shipping files built by 1.0: they install with
  1.2 but cannot be imported. `packages` downloads the candidate builds (cached in
  `~/.cache/mojo-anything/conda`, checked against the channel's sha256) and reads the compiler
  version in each file's header.

A build that ships no precompiled Mojo, whose header cannot be read, or that pins no compiler
version is `unknown`, as is one needing such a package. The report lists packages that lag (with
why), those that import only in an older version, and the unknown ones. On 2026-12-25, with Mojo
1.3.0: 12 of the channel's 97 packages import, 83 lag (among them `emberjson`, `mojo-regex`,
`mojo_datetime`, `crypto`, `lightbug_http`, `mojo-net`), 2 are unknown. With saved
indexes (`--community-index`, `--modular-index`) nothing is downloaded, so what the pins admit
stays unknown, and `--write` refuses them. The summary shows each `community` candidate of a
missing module with its status.

`analyze` says how old the snapshot is wherever it proposes a package or finds none that
imports; `analyze --live-packages` checks those packages on the channels when it runs (it
downloads, as `packages` does) and says so. The table below follows the snapshot: `packages
--write` rewrites it, as does `table --write` (a test fails while it is stale).

A weekly job (`.github/workflows/packages.yml`, Mondays, or by hand from main in the Actions tab)
runs `packages --write` and opens a pull request, on the `packages-refresh` branch, when anything
but the fetch date changed: a status, a new version, a package added or gone
(`scripts/packages_changed.py` says what, one line each). It runs the tests that read the snapshot
and says in the pull request whether they pass. Each run replaces the branch (a fix pushed to it
is lost), and a run that finds main matching again closes the pull request. When only the date
changed it commits nothing, so the snapshot's date is that of its last change. It needs the
repository setting "Allow GitHub Actions to create and approve pull requests"; a pull request it
opens does not start CI until someone pushes to it, or closes and reopens it; and GitHub disables
a scheduled workflow after 60 days without activity in the repository.

<!-- packages table: generated by `capabilities table --write`; do not edit -->
Community packages for Python modules with no Mojo stdlib module, with Mojo 1.3.0, as of 2026-12-25 (`capabilities packages --write` refreshes the snapshot):

| Python module | Package | Status | Why |
| --- | --- | --- | --- |
| `csv` | `mojo_csv` | imports |  |
| `datetime` | `mojo_datetime` | lags | precompiled by Mojo 1.0.0, which Mojo 1.3.0 refuses to import |
| `datetime` | `morrow` | imports |  |
| `datetime` | `small_time` | lags | needs mojo-compiler 0.26.2.0.* |
| `decimal` | `decimojo` | lags | needs mojo-compiler 0.26.1.* |
| `decimal` | `decimo` | imports |  |
| `hashlib` | `crypto` | lags | precompiled by Mojo 1.0.0, which Mojo 1.3.0 refuses to import |
| `hashlib` | `mcrypto` | lags | needs mojo-compiler >=1.0.0,<1.1.0 |
| `http` | `lightbug_http` | lags | needs max >=25.4.0,<26.0a0 |
| `json` | `emberjson` | lags | needs emberserde 0.1.0.*: precompiled by Mojo 1.1.0, which Mojo 1.3.0 refuses to import |
| `re` | `mojo-regex` | lags | precompiled by Mojo 1.0.0, which Mojo 1.3.0 refuses to import |
| `socket` | `lightbug_http` | lags | needs max >=25.4.0,<26.0a0 |
| `uuid` | `uuid` | lags | needs crypto >=0.2.0,<1.0a0: precompiled by Mojo 1.0.0, which Mojo 1.3.0 refuses to import |
<!-- end of packages table -->

## Source builds

Many packages lag only because the channel's build was precompiled by an older Mojo: their
source builds with the current one (#66). On 2026-12-27, with Mojo 1.3.0, `emberjson` (with
`emberserde`), `mojo-regex` (imported as `regex`), `crypto` and `uuid` (with `crypto`) build from
their default branch's head, which `sources` pins; `mcrypto`, `small_time`, `mojo_datetime` and
`lightbug_http` do not (removed `InlineArray` and `fn`, private stdlib names).

```sh
pixi run python -m mojo_anything.capabilities source                  # the matrix's source builds
pixi run python -m mojo_anything.capabilities source emberjson        # what would be fetched; exits 1
pixi run python -m mojo_anything.capabilities source emberjson --yes  # the user said yes: fetch, check, build
```

Without `--yes` nothing is fetched: the plan is printed for the user to accept. With it, each
source the package needs, then the package, is fetched at its pinned commit into
`$XDG_CACHE_HOME/mojo-anything/source` (`~/.cache` by default): a shallow fetch of that one commit,
over https only, with none of the caller's git settings or hooks. Every license file of the
repository (`LICENSE`, `COPYING`, `LICENSE-GPL`, ...) must be a file of its own, not a link, holding the sentences
of the license the entry names, and no copyleft license or BSD-4-Clause advertising clause (MIT, Apache-2.0, Apache-2.0 WITH
LLVM-exception and BSD-3-Clause are checked); none, or another, is refused. Each is then built with
the installed compiler into `source/build/<compiler>/<module>.mojoc`, the folder the command
prints, against the built packages it `needs` and nothing else, so a missing `needs` fails. That
folder is for building by hand (`mojo run -I <folder>`): `bridge build` trusts no file built
earlier and builds the packages a port imports again from the pinned commit as the fetched
repository's objects hold it, verified against their hashes (docs/bridge.md). The package is compiled into the port's extension,
so nothing of it ships with the port. A package is rebuilt when its commit, or that of anything it needs, changes, even
across runs; a build replaces its file whole, and two runs at once wait for each other. Nothing is
copied into this repository: an entry names its repository and commit only, and `source` refuses
a matrix whose `sources` are not well formed.

To add one: build the package from a commit with the matrix's compiler (`mojo package <folder>
-o <module>.mojoc -I <its dependencies>`), check its license, read its source for what reads or
writes files or reaches Python or native code (`std.python`, `open`, `FileHandle`, `std.pathlib`,
`external_call`, ...) and list in `reaches` the public names (functions, methods, types) that
lead there, then add the entry with
that commit and the day's date; `schema_problems` checks its shape. A port's mention of a name in
`reaches` is a call into Python gate refuses (docs/bridge.md). What holds no state a port could
fill with answers need not be listed: mojo-regex's `std.ffi._Global` only caches compiled
patterns, so its `reaches` is empty.

## A new Mojo version

Copy the newest matrix to `mojo-<major>.<minor>.json`, set `mojo`, `compiler` and
`verified_with`, and run `check` under the new compiler: each probe that fails is a claim that
changed. Fix the entry (status, note, probe), then run `packages --write`. Without a matrix for
the installed compiler, the tool says so and stops.

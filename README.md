# mojo-anything

[![CI](https://github.com/msaelices/mojo-anything/actions/workflows/ci.yml/badge.svg)](https://github.com/msaelices/mojo-anything/actions/workflows/ci.yml)

**Make the slow parts of your Python code up to hundreds of times faster with
[Mojo](https://mojolang.org/), and keep exactly the same results.**

Ask your coding agent to port a slow function to Mojo. It comes back with a Mojo version that your
Python code calls the same way, proof that it gives the same results as the original, and the
measured speedup.

## Results

Three real ports from [TheAlgorithms/Python](https://github.com/TheAlgorithms/Python), made with
mojo-anything and called from Python:

| Code | Input | Python | Mojo port | Speedup |
| --- | --- | ---: | ---: | ---: |
| [Levenshtein distance](demo/levenshtein/README.md) | two words of 30 characters | 113 µs | 1.79 µs | **63x** |
| | two words of 100 characters | 1.23 ms | 3.52 µs | **351x** |
| | two words of 400 characters | 22.9 ms | 17.6 µs | **1300x** |
| [Adler-32 checksum](demo/adler32/README.md) | 1000 characters of text | 207 µs | 2.40 µs | **86x** |
| | 1,000,000 characters of text | 205 ms | 1.34 ms | **152x** |
| | 64 K characters of Japanese | 17.5 ms | 427 µs | **41x** |
| [EditDistance, a class](demo/edit_distance/README.md) | two words of 100 characters | 1.89 ms | 98.3 µs | **19x** |
| | two words of 400 characters | 35.2 ms | 1.53 ms | **23x** |

Each matches its original on every recorded call and on thousands of new ones, with no
tolerance.

The more work a call does, the bigger the gain. Very short calls gain little (6-letter words,
5x; 16 characters of text, 3.7x), because the time goes to getting into and out of Mojo.
Below the cost of that crossing, the port loses: a [binary heap](demo/binary_heap/README.md),
a class hierarchy with an abstract root, matches its original but runs an `insert` in 1.4 µs
against Python's 0.2 µs, so it is worth calling from Mojo, not one operation at a time from
Python.

And one C port, called from C, against the original built with `cc -O2`:

| Code | Input | C | Mojo port | Speedup |
| --- | --- | ---: | ---: | ---: |
| [CRC-32 (FreeBSD)](demo/crc32/README.md) | 4 KiB | 8.37 µs | 1.99 µs | **4.2x** |
| | 1 MiB | 2.15 ms | 510 µs | **4.2x** |

The straight C port ran as fast as the original; the gain is the optimization step's
(slicing-by-8), checked against the recording like the rest.

## Quick start

In Claude Code:

```sh
/plugin marketplace add msaelices/mojo-anything
/plugin install mojo-anything@mojo-anything
```

Then ask:

> Port `text_utils.py` to Mojo.

With Codex, Cursor, Gemini CLI or another agent, install the skill:

```sh
npx skills add msaelices/mojo-anything --skill mojo-anything
```

You need Linux x86-64 or macOS 15+ on Apple silicon (Windows through WSL2), and
[pixi](https://pixi.sh). The first run installs Mojo. On macOS the port is checked without the
kernel isolation Linux gives it, and only if you agree.

## What you get

- **A faster version you can switch to.** Same functions, same arguments, same results: your code
  imports the generated module in place of the original. The original stays as the reference until
  you swap it.
- **Proof, not a promise.** The port is done only when it matches the original on every recorded
  call and on fresh inputs it never saw. Checks the agent cannot game guard that verdict.
  [How it is checked](docs/gate.md).
- **A straight answer first.** Before any code is written, you learn whether the code can be ported
  today and whether it will get faster. If the answer is no, the port stops there.
- **Faster still, on request.** Once the port is correct, the agent can switch to a faster
  algorithm or use SIMD, re-checking after each change. That took Levenshtein from 27x to 212x,
  and Adler-32 on long text from 20x to 152x.

## What to port

Good candidates do real work in each call, like the string algorithm above, numeric loops or
dynamic programming. A function that does a few arithmetic operations per call gets slower,
not faster, so port the loop that calls it.

You are told up front what can be ported and what stays in Python:

- **Mojo's limits today.** No inheritance (structs share behavior through traits) and no
  generators (`yield`): a generator stays in Python, and a closed class hierarchy of the unit
  becomes a tagged union ([docs/hierarchies.md](docs/hierarchies.md)).
- **The tool's limit today.** A class is ported whole, as a Mojo struct, or refused whole: it
  needs no base class, no decorator (on the class or its methods), no field that holds an
  instance of a mutable class, and no list or dict field the caller passed in or the class hands out
  ([docs/classes.md](docs/classes.md) has the full list). A base of the unit is the one base
  allowed: its hierarchy is ported whole, closed and with single inheritance
  ([docs/hierarchies.md](docs/hierarchies.md)), and fields may hold instances of immutable
  classes, kept in an arena ([docs/hierarchies.md](docs/hierarchies.md), part 2).
- **Packages.** Mojo's standard library has no regular expressions, JSON or dates. Community
  packages cover them (`mojo-regex`, `emberjson`, `mojo_datetime`, ...), and the tool keeps a
  catalog of the [modular-community](https://repo.prefix.dev/modular-community) channel, checked
  against the compiler, saying which import with it (`capabilities packages` checks again). At
  the last check (2026-12-25), with Mojo 1.3, `morrow` (dates) imports; `mojo-regex` and
  `emberjson` do not, so such calls go back into Python.

## Status

Early: Python code today, C next. See the
[milestones](https://github.com/msaelices/mojo-anything/milestones).

## Learn more

- [How a port is made and checked](docs/), one page per step, and the
  [skill](skills/mojo-anything/SKILL.md) your agent follows.
- Every tool also runs by hand: `path/to/mojo-anything/bin/mojo-anything analyze your_code.py`.
- [Decisions and why](DECISIONS.md); [working on this repo](AGENTS.md), with its commands.
- Modelled on [rust-anything](https://github.com/erkamyaman/rust-anything);
  [what we learned from it](docs/lessons-from-rust-anything.md).

## License

MIT. See [LICENSE](LICENSE).

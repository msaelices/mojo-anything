# Demo: Levenshtein distance, ported to Mojo

The second real port, and the first chosen for speed: `strings/levenshtein_distance.py` from
[TheAlgorithms/Python](https://github.com/TheAlgorithms/Python) (MIT), unchanged. Picked from a
ranking of 13 real pure-Python units because it does much work per call: an O(n·m) dynamic
programming over two strings.

| Folder | What |
| --- | --- |
| `original/` | the original (see `NOTICE.md`) |
| `port/` | `port.mojo`, `test_levenshtein.mojo` (the original's doctests, code-point cases, and the bit-parallel method against the original's table), and what bridge generates |
| `recording/` | 448 recorded cases and `gate.json` |
| `inputs.jsonl` | 24 pairs per function added to the generated ones: classic and empty words, words of 8 to 400 characters, some with accents, CJK, emoji and a combining accent, and code points sharing their low 16 bits (`\U0001F600` against `\uF600`) |

`benchmark_levenshtein_distance` is left out: it takes a callback and times itself.

## The verdict

```
gate: PASS [held-out seed 2225676739]
```

To check it again on your machine, from the repo root: record the original afresh and run gate on
that recording, with a copy of the port (building writes into the port's folder). gate on
`recording/` as committed refuses another time zone or locale, even for a unit that reads neither
([#78](https://github.com/msaelices/mojo-anything/issues/78)). The fresh recording has no
baseline yet, so the verdict adds "no gate.json yet".

```sh
tmp="$(mktemp -d)"
cp -r demo/levenshtein/port "$tmp/port"
pixi run python -m mojo_anything.record demo/levenshtein/original/levenshtein_distance.py --out "$tmp/recording" --inputs demo/levenshtein/inputs.jsonl --messages
pixi run python -m mojo_anything.bridge build "$tmp/port"
pixi run python -m mojo_anything.gate "$tmp/recording" "$tmp/port" --target demo/levenshtein/original/levenshtein_distance.py
```

(The first port, with the table, passed with `--recording-changed` because its review added the
16-bit pairs; the optimized one below passed against that baseline with no flag.)

**No loosening**: all 448 recorded cases match, with no tolerance, no known differences and no
calls into Python (recorded with `--messages`, though every recorded call returns a value, so
there is no message to compare). Held-out inputs and `fuzz` with 1000 inputs per function found
no difference, before and after the optimization.

**Its domain** is `str` arguments, as the original's hints declare. The original also takes any
sequence (lists, tuples, `bytes`); the port refuses those at the boundary (`PortCannotTake`),
which diff counts as a difference, never a match.

## The port

Python walks and measures a `str` by code point, Mojo a `String` by byte, so both words first
become lists of code points (straight from the bytes when all are ASCII). The original's two
functions compute the same distance (one appends to its row, the other writes it in place), so
the port shares one implementation. Tests cover where bytes would give another answer:
`"café"`/`"cafe"` is 1, an emoji against another is 1, a combining accent is an insertion of its
own.

It was ported twice, following the skill's loop and then its optimization step
(`skills/mojo-anything/optimize.md`):

1. **The original's method**: the dynamic programming table, on two rows of `Int` swapped
   instead of rebuilt. gate passed; 27x faster.
2. **Another algorithm, the same distance**: Myers' bit-parallel algorithm (Myers 1999, in its
   block form past 64 code points). A column of the table changes by -1, 0 or +1 from cell to
   cell, so 64 cells fit in two machine words of bits, and a column costs a few word operations
   instead of 64 cell updates: O(⌈m/64⌉·n) instead of O(m·n). The match table has one row per
   distinct code point of the shorter word, found through an array below 256 and a dictionary
   above; when it would pass 2 MiB (long words with thousands of distinct code points), the port
   falls back to the original's table, so memory stays O(m) there. The prefix and suffix both
   words share are skipped first. A new test compares it with the original's table on generated
   words of 0 to 129 code points, around the 64-cell edges, with ASCII and non-ASCII letters.
   gate passed again, with no flag; over 200x faster.

## Bench

`bench`, bridge included, one pinned CPU, over each function's recorded calls (short generated
words and the longer ones of `inputs.jsonl`):

| Function | Original | Table port | Bit-parallel port | Speedup now |
| --- | ---: | ---: | ---: | ---: |
| `levenshtein_distance` | 387 µs | 14.8 µs (27.3x) | 1.83 µs | **212x** |
| `levenshtein_distance_optimized` | 403 µs | 14.7 µs (28.8x) | 1.83 µs | **220x** |

By word length (timeit through the shim, so bridge included, one pinned CPU):

| Words | Original | Table port | Bit-parallel port | Speedup now |
| --- | ---: | ---: | ---: | ---: |
| 6 × 7 (`kitten`/`sitting`) | 6.6 µs | 1.18 µs (5.8x) | 1.23 µs | 5.4x |
| 30 × 30 | 113 µs | 5.4 µs (20.8x) | 1.79 µs | 63x |
| 100 × 100 | 1.23 ms | 46.6 µs (26.4x) | 3.52 µs | 351x |
| 400 × 400 | 22.9 ms | 0.71 ms (32.3x) | 17.6 µs | 1300x |
| 60 × 60, accents, CJK and emoji | 552 µs | 18.4 µs (28.4x) | 3.39 µs | 163x |

The bridge costs about a microsecond a call (two strings in, an `Int` out): all of the port's
time on the shortest words, where no algorithm helps. The table's work grows with the product of
the lengths, the bit-parallel one's with that product over 64, so the gain grows with the words.
This is the shape of unit worth porting; colorsys (#16) did less work per call than one bridge
crossing.

## What the tooling did

Nothing broke: analyze judged it portable, with the right traps (`len` on a `str`, `xs[-1]`, an
untyped list literal, an `Int` that may overflow), and the loop ran in one pass: the port matched
on its first build. The review found one gap: record, fuzz and gate draw strings from a
small fixed alphabet, so a port keeping only the low 16 bits of each code point passed every
check until the pairs above were added (#54 asks for code points from every plane).

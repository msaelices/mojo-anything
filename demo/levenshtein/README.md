# Demo: Levenshtein distance, ported to Mojo

The second real port, and the first one chosen for speed: `strings/levenshtein_distance.py`
from [TheAlgorithms/Python](https://github.com/TheAlgorithms/Python) (MIT), unchanged. It was
picked from a ranking of 13 real pure-Python units because it does a lot of work per call: an
O(n·m) dynamic programming over two strings.

| Folder | What |
| --- | --- |
| `original/` | the original (see `NOTICE.md`) |
| `port/` | `port.mojo`, `test_levenshtein.mojo` (the original's doctests plus code-point cases), and what bridge generates |
| `recording/` | 442 recorded cases and `gate.json` |
| `inputs.jsonl` | 21 pairs per function added to the generated ones: words of 8 to 400 characters, some with accents, CJK, emoji and a combining accent |

`benchmark_levenshtein_distance` is left out: it takes a callback and times itself.

## The verdict

```
gate: PASS [held-out seed 2716339635; no gate.json yet: nothing to ratchet against; this pass sets it]
```

**No loosening at all**: every one of the 442 recorded cases matches, exception messages
included (recorded with `--messages`), with no tolerance, no known differences and no calls
into Python. 100 fresh and 441 near-recorded held-out inputs match, and `fuzz` with 1000 inputs
per function found no difference.

## The port

Python walks and measures a `str` by code point, Mojo a `String` by byte. So both words become
lists of code points first, and the dynamic programming runs on two rows of `Int`, swapped
instead of rebuilt. Both functions of the original compute the same distance (one appends to
its row, the other writes it in place), so the port shares one implementation. The tests check
the cases where bytes would give another answer: `"café"`/`"cafe"` is 1, an emoji against
another is 1, a combining accent is an insertion of its own.

## Bench

`bench`, bridge included, one pinned CPU, over the 221 recorded calls of each function (short
generated words and the longer ones of `inputs.jsonl`):

| Function | Original | Port | Speedup |
| --- | ---: | ---: | ---: |
| `levenshtein_distance` | 401 µs | 14.8 µs | **27.3x** |
| `levenshtein_distance_optimized` | 420 µs | 14.7 µs | **28.8x** |

By word length (timeit through the shim, so bridge included):

| Words | Original | Port | Speedup |
| --- | ---: | ---: | ---: |
| 6 × 7 (`kitten`/`sitting`) | 6.8 µs | 1.18 µs | 5.8x |
| 30 × 30 | 112 µs | 5.4 µs | 20.8x |
| 100 × 100 | 1.23 ms | 46.6 µs | 26.4x |
| 400 × 400 | 23.0 ms | 0.71 ms | 32.3x |
| 60 × 60, accents, CJK and emoji | 521 µs | 18.4 µs | 28.4x |

The bridge costs about a microsecond a call here (two strings in, an `Int` out); the work grows
with the product of the lengths, so the gain grows with it. This is the shape of unit worth
porting, against colorsys (#16), whose calls did less work than one crossing of the bridge.

## What the tooling did

Nothing broke: analyze judged it portable, with the right traps (`len` on a `str`, `xs[-1]`, an
untyped list literal), and the loop ran in one pass, the port matching on its first build.

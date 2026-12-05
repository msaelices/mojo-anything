# Demo: Adler-32, ported to Mojo

The second demo, a checksum: `hashes/adler32.py` from
[TheAlgorithms/Python](https://github.com/TheAlgorithms/Python) (MIT), unchanged. Levenshtein
(`demo/levenshtein`) showed the optimization step changing the algorithm; this one shows the
other half of it, SIMD and `comptime`.

| Folder | What |
| --- | --- |
| `original/` | the original (see `NOTICE.md`) |
| `port/` | `port.mojo`, `test_adler32.mojo` (the original's doctests, code-point cases, and the chunked SIMD sums against the original's loop), and what bridge generates |
| `recording/` | 229 recorded cases and `gate.json` |
| `inputs.jsonl` | 29 calls added to the generated ones: the doctests, empty and one-character strings, accents, CJK, emoji, a combining accent, U+FFFF and U+10FFFF, line separators, ASCII texts of 100 to 30,000 characters (4095, 4096 and 4097 among them, around the port's chunks), non-ASCII texts of 1000 and 4500 code points, U+10FFFF repeated 4500 times, `\xff` 9000 times |

## The verdict

```
gate: PASS [held-out seed 663977326]
```

**No loosening**: all 229 recorded cases match, with no known differences and no calls into
Python (recorded with `--messages`; every call returns a value). The held-out inputs and `fuzz`
with 1000 inputs found no difference, after each step below.

**Its domain** is `str` arguments, as the original's hint says. A `str` with lone surrogates
cannot become a Mojo `String`: the port refuses it at the boundary (`PortCannotTake`), which diff
counts as a difference, never a match.

## The port, in two steps

**1. The straight port.** Walk the code points, both sums modulo 65521 after each one, as the
original does. gate passed on the first build: 15x faster on the recorded calls, 20x on long
texts, about 10 ns per character.

**2. The optimization step** (`skills/mojo-anything/optimize.md`). The checksum is the same if
the modulo is taken once per chunk instead of after every code point (zlib does this). Over a
chunk of n values, the sums are

```
a' = a + Σ x_j
b' = b + n·a + n·Σ x_j − Σ j·x_j
```

so the port adds `x_j` and `j·x_j` across SIMD lanes (`simd_width_of[DType.uint64]()` of them)
and reduces once per chunk of 4096 values. With x_j ≤ 0x10FFFF every term stays below 2⁴⁵, so
`UInt64` never wraps: the port's header says why. `_chunk` is generic over the element type
(`[dt: DType]`, resolved at compile time), so the same code sums a `String`'s bytes when they are
all ASCII (one byte, one code point, no decoding) and decoded code points otherwise. Non-ASCII
text is decoded from UTF-8 into a 4096-value buffer that is reused, chunk after chunk.

A new test compares the chunked sums with the original's loop on lengths around the SIMD width
and the chunk (4095, 4096, 4097, 8191, 8193), with code points up to 127, 255 and 0x10FFFF, and
on U+10FFFF repeated 12,289 times. gate passed again with no flag.

## Bench

By input size (timeit through the shim, so bridge included, one pinned CPU):

| Input | Original | Straight port | Optimized port | Speedup now |
| --- | ---: | ---: | ---: | ---: |
| 16 ASCII chars | 3.4 µs | 1.06 µs (3.2x) | 0.92 µs | 3.7x |
| 1 KB ASCII | 207 µs | 10.9 µs (18x) | 2.40 µs | 86x |
| 64 KB ASCII | 13.1 ms | 622 µs (21x) | 84 µs | 156x |
| 1 MB ASCII | 205 ms | 9.96 ms (20x) | 1.34 ms | 152x |
| 64 K chars, Spanish-like (some accents) | 13.3 ms | | 253 µs | 53x |
| 64 K chars, Japanese kana | 17.5 ms | | 427 µs | 41x |
| 64 K chars, random mix of 1- to 4-byte | 16.9 ms | | 872 µs | 19x |

ASCII text gains most: it is summed straight from the `String`'s bytes. Other text pays for
decoding, most when the byte length changes from one character to the next at random (the
decoder's branch cannot be predicted). A 16-character string is all bridge.

## What the tooling did

Nothing broke. analyze judged it portable, with two risks: `int-overflow` (right to check, and
the sums stay small) and `zero-division` on `% MOD_ADLER` (a false alarm: the divisor is a
module constant, which analyze does not read).

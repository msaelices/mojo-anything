# Demo: Adler-32, ported to Mojo

The second demo, a checksum: `hashes/adler32.py` from
[TheAlgorithms/Python](https://github.com/TheAlgorithms/Python) (MIT), unchanged. Levenshtein
(`demo/levenshtein`) showed the optimization step changing the algorithm; this one shows the
other half of it, SIMD and `comptime`.

| Folder | What |
| --- | --- |
| `original/` | the original (see `NOTICE.md`) |
| `port/` | `port.mojo`, `test_adler32.mojo` (the original's doctests, code-point cases, and the chunked SIMD sums against the original's loop), and what bridge generates |
| `recording/` | 231 recorded cases and `gate.json` |
| `inputs.jsonl` | 31 calls added to the generated ones: the doctests, empty and one-character strings, accents, CJK, emoji, a combining accent, U+FFFF and U+10FFFF, line separators, ASCII texts of 100 to 30,000 characters (4095, 4096 and 4097 among them, around the port's chunks), non-ASCII texts of 1000 and 4500 code points, U+10FFFF repeated 4500 and 8192 times, `é` 4096 times (non-ASCII text exactly two and one chunks long), `\xff` 9000 times |

## The verdict

```
gate: PASS [held-out seed 3878942271; --recording-changed: the recording is not checked against the last pass's]
```

To check it again on your machine, from the repo root: record the original afresh and run gate on
that recording, with a copy of the port (building writes into the port's folder). gate on
`recording/` as committed refuses another time zone or locale, even for a unit that reads neither
([#78](https://github.com/msaelices/mojo-anything/issues/78)). The fresh recording has no
baseline yet, so the verdict adds "no gate.json yet".

```sh
tmp="$(mktemp -d)"
cp -r demo/adler32/port "$tmp/port"
pixi run python -m mojo_anything.record demo/adler32/original/adler32.py --out "$tmp/recording" --inputs demo/adler32/inputs.jsonl --messages
pixi run python -m mojo_anything.bridge build "$tmp/port"
pixi run python -m mojo_anything.gate "$tmp/recording" "$tmp/port" --target demo/adler32/original/adler32.py
```

(`--recording-changed`, with the user's yes, because the review added two inputs and the unit was
recorded again; the next run, against this baseline, needs no flag.)

**No loosening**: all 231 recorded cases match, with no known differences and no calls into
Python (recorded with `--messages`; every call returns a value). The held-out inputs and `fuzz`
with 1000 inputs found no difference, after each step below. fuzz draws short strings, so the
chunk and SIMD edges are checked by the long recorded inputs and the port's own test, not by
fuzz.

**Its domain** is `str` without lone surrogates. The original also takes those
(`adler32('\ud800')` is 3623999489), but a Mojo `String` cannot hold them, so the port refuses
them at the boundary (`PortCannotTake`): a difference, never a match. A `PythonObject` parameter
could take them, at the cost of a declared call into Python. fuzz never draws such strings, so
only a recorded case would show it (#54).

## The port, in two steps

**1. The straight port.** Walk the code points, both sums modulo 65521 after each one, as the
original does. gate passed on the first build: 15x faster on the recorded calls, 20x on long
texts, about 10 ns per character.

**2. The optimization step** (`skills/mojo-anything/optimize.md`), in two kept changes, each
gated and timed (the table below): **2a**, the chunked SIMD sums with the ASCII path, other text
decoded into a list by Mojo's `codepoints()`; **2b**, a hand-written decoder into a reused
buffer instead, which more than doubled the gain on non-ASCII text (a decoder into a list, tried
in between, was timed but not kept as a step). The checksum is the same if the modulo is taken once per chunk instead of after every code point (zlib does this). Over a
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
on U+10FFFF repeated 12,289 times. gate passed after each change with no flag. The review then
added two recorded inputs (non-ASCII text exactly one and two chunks long), and the unit was
recorded again: see the verdict.

## Bench

`bench`, bridge included, one pinned CPU, over the 231 recorded calls (mostly short generated
strings, and the long ones of `inputs.jsonl`): original 155 µs, port 2.62 µs per call, **59x**.

By input size (timeit through the shim, so bridge included, one pinned CPU):

| Input | Original | 1. Straight | 2a. SIMD, list | 2b. SIMD, buffer (now) |
| --- | ---: | ---: | ---: | ---: |
| 16 ASCII chars | 3.4 µs | 3.2x | 3.6x | 0.92 µs, **3.7x** |
| 1000 ASCII chars | 207 µs | 18x | 86x | 2.40 µs, **86x** |
| 64,000 ASCII chars | 13.1 ms | 21x | 159x | 84 µs, **156x** |
| 1,000,000 ASCII chars | 205 ms | 20x | 156x | 1.34 ms, **152x** |
| 64,000 chars, Spanish-like (some accents) | 13.3 ms | | | 253 µs, **53x** |
| 64,000 chars, Japanese kana | 17.5 ms | | | 427 µs, **41x** |
| 64,000 chars, random mix of 1- to 4-byte | 16.9 ms | 12x | 11x | 872 µs, **19x** |

ASCII text gains most: it is summed straight from the `String`'s bytes. Other text pays for
decoding (one non-ASCII character sends the whole text through the decoder), most when the byte
length changes from one character to the next at random (the decoder's branch cannot be
predicted). A 16-character string is all bridge.

## What the tooling did

Nothing broke. analyze judged it portable, with two risks: `int-overflow` (right to check, and
the sums stay small) and `zero-division` on `% MOD_ADLER` (a false alarm: the divisor is a
module constant, which analyze does not read).

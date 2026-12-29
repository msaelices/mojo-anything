# Demo: CRC-32 in C, ported to Mojo

The first C demo (#21): Gary S. Brown's CRC-32 as FreeBSD carries it, the table-driven loop
behind zlib's, Ethernet's and PNG's checksum. It shows the C path end to end, on real code: analyze,
bridge, record, port, diff, fuzz, gate and bench, the last against the original compiled with
optimizations, both libraries in one C program.

| Folder | What |
| --- | --- |
| `original/` | `crc32.c`, extracted from FreeBSD with its terms (see `NOTICE.md`) |
| `port/` | `port.mojo` (the two functions; the original's exported `crc32_tab` is not ported: a C host that reads the table links the original), and `test_crc32.mojo` (the check value, the table, chaining, and the eight-byte loop against the original's on every length up to 80) |
| `recording/` | 452 recorded cases and `gate.json` |
| `inputs.jsonl` | 85 calls added to the generated ones: the empty buffer, CRC-32's check input `123456789`, a pangram, `00`, `ff ff ff ff`, every byte value, seeded random buffers of 7 to 16,384 bytes (around multiples of 8 and 4096), and `crc32_raw` on them from three registers |
| `straight.mojo` | step 1, the straight port, for the timings below |
| `time_sizes.c` | the by-size timings below |

## The verdict

The first pass, which wrote `gate.json`:

```
gate: PASS [held-out seed 1053475266; no gate.json yet: nothing to ratchet against; this pass sets it]
```

A C recording names its compiler, flags and platform (`cc (GCC) 16.2.1 20260810`, `-O2`,
linux-x86_64), and diff and gate trust it only there: with another compiler they refuse it
("record the unit again"). Recording is deterministic, so on another machine record the unit
again from `inputs.jsonl`, check that it gives the committed cases byte for byte, and gate the port
against that (from the repo root, on a copy: gate writes `gate.json`):

```sh
tmp="$(mktemp -d)"
cp -r demo/crc32 "$tmp/"
pixi run python -m mojo_anything.record "$tmp/crc32/original/crc32.c" --out "$tmp/rec" --inputs "$tmp/crc32/inputs.jsonl"
cmp "$tmp/rec/cases.jsonl" demo/crc32/recording/cases.jsonl && echo "the recording holds here"
pixi run python -m mojo_anything.gate "$tmp/rec" "$tmp/crc32/port" --target "$tmp/crc32/original/crc32.c"
```

On the recording's own compiler, gate on the committed recording passes as it is.
`tests/test_demo_crc32.py` does the first three steps and a diff on every run of the tests.

**No loosening**: all 452 recorded cases match, with no known differences. gate's held-out
inputs (100 fresh, 428 near the recorded ones) and `fuzz` with 1000 inputs per function found no
difference, after each step below.

## The port, in two steps

**1. The straight port.** One byte per step through a 256-entry table, as the original. The
table is not pasted in: it is computed at compile time (`comptime TABLES = _tables()`) from the
polynomial, and kept in static memory (`global_constant`), as C keeps `crc32_tab`. gate passed
on the first build, and bench found it **the same speed** as the original (1.01x, 1.02x): both
compilers make the same loop of the table. It is `straight.mojo`.

**2. The optimization step** (`skills/mojo-anything/optimize.md`): slicing-by-8 (Intel's method; zlib uses
related table methods in C: slicing-by-4 through 1.2.11, braids since).
Table k gives the register's change from a byte with k more bytes still to pass through it, so
eight bytes are looked up independently and xored together, instead of each waiting for the
last. The last 0 to 7 bytes go one at a time, as before. A new test compares it with the original's
loop on every length up to 80, from every offset in an eight-byte step, from three registers;
planting a wrong table index fails 3 of the 4 tests. gate passed with no flag.

## Bench

`bench`, over the 452 recorded calls (mostly short generated buffers, and the long ones of
`inputs.jsonl`), both libraries in one C program, each call through a function pointer, one pinned
CPU, the original built with `cc -O2` (as `record` built it):

```
crc32_raw  faster    4.20x  original 281 ns, port 66.8 ns per call  (margin 10%, 251 recorded calls)
crc32      faster    4.22x  original 351 ns, port 83.7 ns per call  (margin 10%, 201 recorded calls)
```

By size (`time_sizes.c`: both libraries in one program, the best of 7 samples of 50 ms or more,
one pinned CPU):

| Bytes | Original (`cc -O2`) | 1. Straight | 2. Slicing-by-8 (now) |
| ---: | ---: | ---: | ---: |
| 16 | 17.8 ns | 1.08x | 4.4 ns, **4.0x** |
| 256 | 505 ns | 1.02x | 120 ns, **4.2x** |
| 4096 | 8.37 µs | 1.02x | 1.99 µs, **4.2x** |
| 65,536 | 134 µs | 1.01x | 31.9 µs, **4.2x** |
| 1,048,576 | 2.15 ms (0.49 GB/s) | 1.01x | 510 µs (2.06 GB/s), **4.2x** |

The 16-byte row is mostly the call itself, and moves with the machine's load (from 2x to 4x
here, both sides slower when the machine is busy); from 256 bytes up the speedup held at 4.2x to
4.4x.

The original built with `cc -O3 -march=native` is no faster (the same 0.49 GB/s): its loop is one
chain of dependent loads, which no flag breaks. The speedup is the algorithm's, not Mojo's over C.
The port made it a small change, checked against the
recording, with the table still derived at compile time rather than 2048 constants pasted in.

To run it:

```sh
s="$(mktemp -d)"
cc -O2 -shared -fPIC demo/crc32/original/crc32.c -o "$s/original.so"
pixi run mojo build demo/crc32/port/port.mojo --emit shared-lib -o "$s/port.so"
pixi run mojo build demo/crc32/straight.mojo --emit shared-lib -o "$s/straight.so"  # step 1
cc -O2 demo/crc32/time_sizes.c -o "$s/time_sizes" -ldl
taskset -c 2 "$s/time_sizes" "$s/original.so" "$s/port.so"
taskset -c 2 "$s/time_sizes" "$s/original.so" "$s/straight.so"  # step 1
```

## What the tooling did

Nothing broke. analyze judged it portable, with one risk: `>>` in `crc32_raw` ("a right shift of
a negative value is implementation-defined"), a false alarm here, since `crc` is a `uint32_t`:
analyze flags every `>>` without reading its operand's type. bridge wrote the `abi("C")` stubs
(the `void *` buffer as `ImmPointer[UInt8, ...]` and its `size_t`). bench's own check, which
compares each side with the recording before timing, passed on both.

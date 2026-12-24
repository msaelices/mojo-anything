# Demo: a class, EditDistance, ported to Mojo

The first real port of a class: `dynamic_programming/edit_distance.py` from
[TheAlgorithms/Python](https://github.com/TheAlgorithms/Python) (MIT), unchanged. Picked from
the 302 files of that repository with a line starting `class` (tests left out): of the classes
analyze judges portable, it
is the one with typed fields, no file I/O, and real work per call, an O(n·m) dynamic programming
over two strings. It needed one change to the tooling first: its table is a `list[list[int]]`
field, which bridge could not convert until [#94](https://github.com/msaelices/mojo-anything/issues/94).

| Folder | What |
| --- | --- |
| `original/` | the original (see `NOTICE.md`) |
| `port/` | `port.mojo`, `test_edit_distance.mojo` (the original's doctests, code points, the table each method leaves behind, both methods agreeing, a 50,000-letter word), and what bridge generates |
| `recording/` | 322 recorded cases and `gate.json` |
| `time_methods.py` | the timings per word size below (bench times the recorded mix) |
| `inputs.jsonl` | 19 sequences of calls added to the generated ones: the doctests, accents, CJK, emoji and a combining accent, code points sharing their low 16 bits, DNA-like words of 8 to 183 letters, and two words of 300 and 400 letters for the bottom-up method only |

## The verdict

```
gate: PASS [held-out seed 3949424635]
```

To check it again on your machine, from the repo root, on a copy (bridge build and gate write
into the port and recording folders):

```sh
tmp="$(mktemp -d)"
cp -r demo/edit_distance "$tmp/"
pixi run python -m mojo_anything.bridge build "$tmp/edit_distance/port"
pixi run python -m mojo_anything.gate "$tmp/edit_distance/recording" "$tmp/edit_distance/port" --target "$tmp/edit_distance/original/edit_distance.py"
```

**No loosening**: all 322 recorded cases match (recorded with `--messages`), with no tolerance,
no known differences and no calls into Python. Each case compares the result and the instance's
state after the call: both words and the whole table, so the port must leave the same cells
filled as the original, not only return the same distance. Held-out inputs, fresh and near the
recorded ones, and `fuzz` with 1000 inputs per function (1204 compared) found no difference; so
did 3000 random pairs of words over NUL, a combining accent, CJK, emoji and U+10FFFF, comparing
the result, both words and the whole table after each method.

**Its domain** is `str` arguments, as the original's hints declare. The original also takes any
sequence (lists, tuples, `bytes`), and a `str` with lone surrogates; the port refuses those at the
boundary (`PortCannotTake`), which diff counts as a difference, never a match.

The original's top-down method recurses once per code point of both words, so it raises
`RecursionError` from 500 + 500 different letters on (about 1000 levels). The port keeps its own
stack and returns the distance there, for any length: on the native stack it would crash the
process instead, sooner on a thread with a small stack (128 KB is a common default). The recording
stays below that: the longest pair, 180 and 183 letters, goes to both methods; the 300- and
400-letter pairs only to the bottom-up one.

## The port

A class becomes a struct with the same fields, typed: `word1: String`, `word2: String` and
`dp: List[List[Int]]`. The constructor and the two public methods keep their signatures; the
private `__min_dist_top_down_dp` becomes a free function. Python indexes a `str` by code point,
Mojo a `String` by byte, so each call first turns both words into lists of code points (straight
from the bytes when all are ASCII); `"café"`/`"cafe"` is 1, an emoji against another is 1.

The top-down method follows the original's recursion with the same memo, on a stack of its own,
so it fills exactly the cells the original fills and leaves the rest at -1; a recorded state shows
any other choice. The order it fills them in does not matter: a cell's value, and which cells it
asks for, depend only on the cell. The
bottom-up one fills the whole table. Each call rebuilds the table, as the original does: the
state after a call is the original's state after it.

## What a class costs

**Ownership.** The struct owns its fields; nothing is shared with Python. The shim's object wraps
the Mojo value, and each method runs on it in place: the bindings reach the struct through the
Python object (`downcast_value_ptr`), with no copy of the instance. The top-down walk takes the
code points as borrowed `List[UInt32]` and the table as `mut`, so it never copies them either.

**Copies per call**: the two words, converted from Python (bridge); keeping them in `self.word1`
and `self.word2` copies no text (a Mojo `String` is copy-on-write); one list of code points per
word; and the table, built row by row: an outer list and one row per code point of the first word
(plus one for the bottom-up method). The top-down method also keeps its own stack. Nothing else.

**Reading a field** converts that field, and only it: after a 100 × 100 call, `obj.word1` takes
0.4 µs and `obj.dp`, a 101 × 101 table, 0.3 ms. Until
[#101](https://github.com/msaelices/mojo-anything/issues/101) each read converted the whole state,
so `obj.word1` took 2.16 ms and `obj.dp` 4.8 ms. A field read is a copy: it is read-only (a change
raises), so a caller cannot change a copy believing it changes the instance. Callers of this
class call its methods and use the distance they return.

## Speed

`bench`, over the recorded calls (most words a few letters long, the longest 400), through the
shim, on one pinned CPU, on the copy built above:

```sh
pixi run python -m mojo_anything.bench "$tmp/edit_distance/recording" "$tmp/edit_distance/port" --target "$tmp/edit_distance/original/edit_distance.py"
```

```
bench: 3 functions timed: 2 faster, 0 same, 1 slower (both sides pinned to CPU 10, every thread)

  EditDistance.__init__            slower    0.43x  original 180 ns, port 423 ns per call  (margin 18%, 69 recorded calls)
                                   the original takes 180 ns per call, less than crossing the bridge costs: port it together with its caller, or pass the work in batches
  EditDistance.min_dist_top_down   faster    7.68x  original 208 µs, port 26.7 µs per call  (margin 10%, 137 recorded calls)
  EditDistance.min_dist_bottom_up  faster   18.63x  original 576 µs, port 30.7 µs per call  (margin 13%, 116 recorded calls)
```

Each method call runs on an instance built from its recorded state before the clock starts, so
the time is the call's. The constructor only sets three empty fields: building the Mojo struct
through the bridge costs more than that.

Per word size, `timeit` through the shim (bridge included), on one pinned CPU, the best of 5
(`taskset -c 3 pixi run python demo/edit_distance/time_methods.py`, after `bridge build`):

| Method | Words | Original | Port | Speedup |
| --- | --- | ---: | ---: | ---: |
| `min_dist_bottom_up` | 6 × 7 (`kitten`/`sitting`) | 10.0 µs | 2.3 µs | 4x |
| `min_dist_bottom_up` | 30 × 30 | 172.2 µs | 11.0 µs | 16x |
| `min_dist_bottom_up` | 100 × 100 | 1.89 ms | 98.3 µs | 19x |
| `min_dist_bottom_up` | 400 × 400 | 35.22 ms | 1.53 ms | 23x |
| `min_dist_bottom_up` | 60 × 60, accents, CJK and emoji | 829.1 µs | 35.7 µs | 23x |
| `min_dist_top_down` | 6 × 7 (`kitten`/`sitting`) | 13.3 µs | 3.3 µs | 4x |
| `min_dist_top_down` | 30 × 30 | 289.1 µs | 35.7 µs | 8x |
| `min_dist_top_down` | 100 × 100 | 3.36 ms | 385.9 µs | 9x |
| `min_dist_top_down` | 60 × 60, accents, CJK and emoji | 1.09 ms | 115.3 µs | 9x |

The gain is smaller than Levenshtein's table port (27x), for the reason the class is shaped
this way: the table is state, so the port must build all of it, row by row, and keep it, where a
function can keep two rows. The top-down method pays a step of its walk per cell in both
languages.

## What the tooling did

- **analyze** judged the class portable at once, with one risk (an untyped `[]`).
- **bridge** typed the two methods from their hints and left the three fields `PythonObject`,
  with a warning each: the original's `__init__` gives no hints. Typing them was the port's first
  edit. `dp` needed `List[List[Int]]`, which bridge did not convert: #94 added lists of lists,
  with the aliasing checks they need (a row twice, a row shared with an argument or a result).
- **record** refused the class until #94: a field could hold a list of immutable values only.
- **gate** failed `self-contained-run` on a relative port folder
  ([#99](https://github.com/msaelices/mojo-anything/issues/99), fixed in #102); this pass ran on
  absolute paths, as the command above does.
- **The review** caught what no check could: the first port recursed on the native stack, and
  crashed the process on long words where the original raises `RecursionError`. gate and fuzz run
  short words on the main thread; the port now keeps its own stack.
- **bench** could not time methods until [#100](https://github.com/msaelices/mojo-anything/issues/100). Field reads converted the whole state, until #101.

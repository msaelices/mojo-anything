# Demo: a class hierarchy with an abstract root, a binary heap, ported to Mojo

The first real port of a class hierarchy ([#85](https://github.com/msaelices/mojo-anything/issues/85)):
`algorithms/data_structures/heap.py` from [keon/algorithms](https://github.com/keon/algorithms)
(MIT), unchanged. `AbstractHeap` (`metaclass=ABCMeta`) declares five `@abstractmethod`s;
`BinaryHeap` implements them, a min-heap over a list with a sentinel at index 0. It is the first
real hierarchy analyze judges portable unchanged, once abstract roots were added: the other
hierarchies of keon/algorithms (its stack, queue and hash table) and those tried in
TheAlgorithms/Python and the standard library are refused for other reasons (`__iter__` and
other special methods, `@property`, `@dataclass`, mutable class attributes, fields shared with a
caller, ...). It needed one change to the tooling first:
`min_child`'s result may pass 64 bits, which only a `PythonObject` result holds, and a method
could not declare one until [#158](https://github.com/msaelices/mojo-anything/issues/158).

| Folder | What |
| --- | --- |
| `original/` | the original (see `NOTICE.md`) |
| `port/` | `port.mojo`, `test_heap.mojo` (the repository's own unit tests, Python's indexing, heap order over 2000 calls), and what bridge generates |
| `recording/` | 1314 recorded cases, `known-diffs.jsonl` and `gate.json` |
| `time_methods.py` | the timings per heap size below |
| `inputs.jsonl` | 21 sequences of calls added to the generated ones: the repository's unit tests, heaps of 1 to 33 values filled and emptied (one `remove_min` too many), duplicates, sorted and reverse-sorted input, the 64-bit limits, interleaved inserts and removals, the helpers called directly, `min_child` from index `2**62 - 1` to `2**63 - 1` and below `-2**62`, and 300 values in and out |

## The verdict

```
gate: PASS [held-out seed 1881693100; 21 recorded cases accepted by known-diffs.jsonl; 3 fresh held-out inputs accepted by known-diffs.jsonl; 18 near held-out calls accepted by known-diffs.jsonl]
```

The first pass took `--accept-known-diffs 5` (the five lines below); `gate.json` keeps that count,
so a later pass needs no flag, and refuses one more line. Held-out inputs reach the accepted
refusal too: they draw ints from the same edges.

To check it again on your machine, from the repo root, on a copy (bridge build and gate write
into the port and recording folders):

```sh
tmp="$(mktemp -d)"
cp -r demo/binary_heap "$tmp/"
pixi run python -m mojo_anything.bridge build "$tmp/binary_heap/port"
pixi run python -m mojo_anything.gate "$tmp/binary_heap/recording" "$tmp/binary_heap/port" --target "$tmp/binary_heap/original/heap.py"
```

1293 of the 1314 recorded cases match (recorded with `--messages`), with no tolerance and no
calls into Python but one, declared (below). Each case compares the result and the instance's
state after the call: the size and the whole list, so the port must leave every value where the
original does, not only return the same minimum. Held-out inputs, fresh and near the recorded
ones, and `fuzz` found no other difference.

**Its domain** is ints within 64 bits, for the values and the positions: a Mojo `Int`. The other
21 recorded cases pass an int beyond that (`insert(2**64)`, `perc_up(-2**70)`, or a state already
holding one), which the original takes and the port refuses at the boundary (`PortCannotTake`).
`recording/known-diffs.jsonl` accepts exactly that refusal for the five methods, with the reason;
any other difference in those calls would still fail, and gate counts each accepted case apart
from the matches. The generated cases reach them because `generate.EDGE_INTS` holds ints past
64 bits; callers of a heap of 64-bit ints never pass one.

**The abstract root.** `AbstractHeap` is a case of the Mojo union, as Python lets no caller build
it: its struct, which bridge writes whole, raises Python's own `TypeError` ("Can't instantiate
abstract class AbstractHeap without an implementation for abstract methods ..."), and the shim
raises it before reading the arguments, as Python does. Its five abstract methods are no methods
of it ([hierarchies.md](../../docs/hierarchies.md)).

## The port

`BinaryHeap` becomes a struct with the same fields, typed: `current_size: Int` and
`heap: List[Int]`. Each method keeps its name and signature; the code is the original's, line for
line, with two differences a Python list hides:

- **Indexing.** A Python list reads from the end with a negative index and raises `IndexError`
  out of range; a Mojo `List` does neither. Every read goes through `_at`, which does both, with
  Python's messages. The methods are public, and the generated calls pass any index: the original
  answers `min_child(-1)` from the last two values, and the port does too.
- **Overflow.** Python's ints have no limit, so `2 * index` never overflows there. The port writes
  each comparison so it cannot (`2 * index <= current_size` is `index <= current_size // 2`, and
  `2 * index + 1 > current_size` is `index >= current_size // 2 + current_size % 2`), and
  `min_child`, which returns `2 * index` when the index has no children, returns a `PythonObject`:
  a Python int, built from the Mojo `Int` when it fits and by Python's own `*` from index `2**62`
  on. That is the port's one call into Python, declared by the method's result type (#158). An
  index below `-2**62` makes Python's `heap[2 * index]` raise "cannot fit 'int' into an
  index-sized integer"; so does the port. One state no method reaches stays apart: a caller that
  sets `current_size` to `2**63 - 1` and inserts gets the same `IndexError`, but Python's size has
  gone on to `2**63`, which the port's `Int` cannot hold; it stays at `2**63 - 1`.

As the original, `perc_down(0)` never returns on most heaps (the index stays 0): the port loops
too, and a Ctrl-C that stops Python's loop does not stop Mojo's. And as every class of a closed
hierarchy ([hierarchies.md](../../docs/hierarchies.md)), the port's `BinaryHeap` cannot be
subclassed: a subclass of it is refused with a `TypeError`.

## Speed

`bench` times only the calls that match the recording, and with a known difference accepted for a
method it times none of that method's: here, only the constructors. Per heap size, `timeit`
through the shim (bridge included), on one pinned CPU, the best of 5
(`taskset -c 3 pixi run python demo/binary_heap/time_methods.py`, after `bridge build`):

| Calls | Heap size | Original | Port | Speedup |
| --- | --- | ---: | ---: | ---: |
| `insert` one value | 10 | 0.2 µs | 1.4 µs | 0.1x |
| `remove_min` then `insert` | 10 | 1.1 µs | 1.9 µs | 0.6x |
| 10 × `insert` from empty | 10 | 3.3 µs | 15.8 µs | 0.2x |
| `insert` one value | 1,000 | 0.3 µs | 1.4 µs | 0.2x |
| `remove_min` then `insert` | 1,000 | 3.3 µs | 2.0 µs | 1.7x |
| 1,000 × `insert` from empty | 1,000 | 340.6 µs | 1.42 ms | 0.2x |
| `insert` one value | 100,000 | 0.3 µs | 1.4 µs | 0.2x |
| `remove_min` then `insert` | 100,000 | 6.1 µs | 2.1 µs | 2.9x |
| 100,000 × `insert` from empty | 100,000 | 40.32 ms | 137.91 ms | 0.3x |

The heap size is the heap's at the start of each run of 2000 calls (`insert` adds 2000 values).
The shim's own Python is most of the crossing: the extension's method alone costs about 0.1 µs.

A heap operation does O(log n) work, a few hundred nanoseconds in Python, less than crossing the
bridge costs (about 1.2 µs a call here, most of it in the shim's Python: it checks the argument,
finds the Mojo value and converts the result). Only `remove_min` on a large heap, which walks the
whole height, pays for the crossing. So this port is worth it from Mojo, or ported together with
its caller (a priority queue's whole loop, a heap sort), not called one operation at a time from
Python: the same advice bench gives for any call this cheap.

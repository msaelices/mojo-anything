# Making a port faster, after gate passes

A port that passes gate is correct; this guide is for when the user wants more speed than the
straight port gives. The rule stays: **the port keeps the original's results, not its method.**
Any change that gives the same result for every input is allowed, and gate decides.

## The loop

One change at a time, starting from a passing gate:

1. Make one change to `port.mojo` (or the helpers it imports).
2. `bridge build`, then the port's tests, `diff`, `fuzz`, `gate`.
3. `bench`, on a quiet machine. bench compares the port with the original, not its last
   version, so compare the speedup before and after: keep the change only if gate passes
   **and** the new speedup beats the old by more than both runs' margins together; otherwise
   undo it. A change that speeds up one function and slows another is the user's call.
4. Commit the change with the new `gate.json`, then go to the next.

Stop when bench stops improving, or when what is left is the bridge itself (below). Report each
kept step with bench's numbers before and after.

## What to try, in order

### 1. The bridge

Each call converts its arguments in and its result out. When the original does a few
microseconds of work per call, the crossing is the cost and no change inside the port moves it;
bench says so ("port it together with its caller, or pass the work in batches"). Port the
calling loop instead (a new unit, from analyze), or ask the user about a batch function. Do not
optimize the inside of a port that bench finds slower for this reason.

### 2. The algorithm

The original's method is often the textbook one. A faster algorithm that computes the same
value for **every** input is fair: the port of TheAlgorithms' Levenshtein distance
(`demo/levenshtein`) went from 27x to over 200x faster by replacing the O(n·m) table with Myers'
bit-parallel algorithm (64 cells of a column in one machine word) and skipping the prefix and
suffix both words share.

- Same value for every input, not most: no heuristic, no early exit that is right only
  usually, no approximate method, no reordering of float arithmetic (section 5).
- In the port's tests, compare the new method with a plain transcription of the original's,
  on generated inputs around the new code's edges (for Myers: lengths 63, 64, 65 and 129, where
  one word of bits becomes two). The transcription lives in the test file, never in the port.
- fuzz with more inputs than its default (`--examples 1000`) after the change.
- Say in the port's header which algorithm it uses and where it comes from.

### 3. The data

- Give every value a Mojo type: a `PythonObject` costs a call into Python for each operation.
- Convert once, at the start: a `String` walked by code point becomes a `List[UInt32]`, with a
  fast path when every byte is ASCII (one byte, one code point).
- The smallest type that holds the values (`UInt32` for code points, `UInt8` for bytes): more
  of them fit in a cache line and a SIMD register.
- Watch memory (gate does not measure it): a faster method may trade it for time (a table per
  distinct value, per block). Bound it, falling back to the original's method past a limit, as
  the Levenshtein port does.
- Reserve capacity (`List[T](capacity=n)`), and swap two buffers instead of building a new one
  per iteration.

### 4. Ownership: copy only what you must

Python passes references and never copies on its own. A Mojo port copies when a value is
assigned or passed to `var`, and a copy of heap memory per call or per iteration can cost more
than the work. Mojo 1.2 refuses an implicit copy of a `List` (or of a struct holding one): "cannot
be implicitly copied". A `String` is `ImplicitlyCopyable`, so its copies are silent, and so are a
struct's if it is declared `ImplicitlyCopyable`. Say how each value is passed:

- **Borrow by default.** An argument is `imm` (read-only, no copy) unless declared otherwise.
- **`mut` to change the caller's value in place**, without copying it in and out.
- **`var` to take ownership**, and hand the value over with the transfer sigil `^` when the
  caller no longer needs it (`consume(b^)`): it moves, it is not copied, and using it afterwards
  is a compile error. Without `^`, a `List` needs `.copy()`; a `String` is copied silently.
- **A local you return or no longer use moves: `return l^`**, never `.copy()`, even when the
  error message says "cannot be implicitly copied". `.copy()` only when both values must live on.
- **`ref` to return a reference** to a field instead of a copy of it; the origin names the field
  (`-> ref[buf.data] List[Int]`, not `ref[buf]`).
- **A struct that owns heap memory is `Copyable`, not `ImplicitlyCopyable`.** Every copy is then
  an explicit `.copy()`, so you can count them. `ImplicitlyCopyable` is for structs of trivial
  fields only (Mojo refuses it with a `List` field, not with a `String` one).
- **Keep the original's aliasing.** Python's `b = a` shares one object: in Mojo that is
  `ref b = a`, not `var b = a.copy()` (a later `b.append(x)` must change `a`). Return a `ref` only
  where the original returned the object itself (`return self.data`), and a copy where it built a
  new one (`list(self.data)`, `self.data[:]`, `sorted(...)`). diff compares the arguments after
  each call, so a wrong choice that shows there fails gate; one that does not show is still
  wrong.

```mojo
@fieldwise_init
struct Buffer(Copyable, Movable):
    """Owns heap memory: Copyable (explicit `.copy()`), not ImplicitlyCopyable."""

    var data: List[Int]


def total(buf: Buffer) -> Int:
    """Borrows (`imm`, the default): no copy, the caller keeps its value."""
    var s = 0
    for x in buf.data:
        s += x
    return s


def grow(mut buf: Buffer, n: Int):
    """Mutates the caller's value in place: no copy."""
    for i in range(n):
        buf.data.append(i)


def consume(var buf: Buffer) -> Int:
    """Takes ownership: the caller gives it up with `^`, or pays an explicit copy."""
    return len(buf.data)


def items(ref buf: Buffer) -> ref[buf.data] List[Int]:
    """Returns a reference to the caller's field: no copy of the list."""
    return buf.data


def main():
    var a = Buffer([1, 2, 3])
    grow(a, 2)
    print(total(a))
    items(a)[0] = 10
    print(a.data[0])
    var b = a.copy()  # explicit: a heap copy you can see
    print(consume(b^))  # moved: b is gone, no copy
    print(consume(a^))
```

```output
7
10
5
5
```

What crosses the bridge is converted, so it is copied whatever the port does: a `str` becomes a
`String`, a `list` a `List`, and back. Convert once per call, never per element, and keep the hot
loop on Mojo values.

### 5. The hot loop: comptime and SIMD

Constants and sizes known at compile time go in `comptime`, so the compiler folds them. A loop
over numbers can run several lanes at a time with `SIMD`; `simd_width_of[DType.int64]()` gives
this CPU's native width. The Adler-32 port (`demo/adler32`) does both: sums across lanes, one
modulo per chunk instead of one per value, and one function generic over the element type
(`[dt: DType]`) for a `String`'s ASCII bytes and for decoded code points; 20x became 152x.

```mojo
from std.sys import simd_width_of


def total(xs: List[Int64]) -> Int64:
    """Sum of ints, W lanes at a time: exact, since int addition is associative."""
    comptime W = simd_width_of[DType.int64]()
    var p = xs.unsafe_ptr()
    var acc = SIMD[DType.int64, W](0)
    var i = 0
    while i + W <= len(xs):
        acc += p.unsafe_load[width=W](i)
        i += W
    var s = acc.reduce_add()
    while i < len(xs):
        s += xs[i]
        i += 1
    return s


def main():
    var xs = List[Int64]()
    for i in range(1003):
        xs.append(Int64(i))
    print(total(xs))
```

```output
502503
```

**Lanes reorder the arithmetic.** Ints (that do not overflow 64 bits) and lane-by-lane float
operations give the same results. A float **reduction** across lanes does not: the sum is taken
in another order and the last digits change. Not allowed, though gate sees it only when its
inputs show the difference. Here the original adds one by one and gets `1.0`; two lanes get
`2.0`:

```mojo
def main():
    var xs: List[Float64] = [1.0e16, 1.0, -1.0e16, 1.0]
    var one_by_one = 0.0
    for x in xs:
        one_by_one += x
    # Two lanes: [1e16, 1] + [-1e16, 1], then the lanes are added.
    var p = xs.unsafe_ptr()
    var acc = p.unsafe_load[width=2](0) + p.unsafe_load[width=2](2)
    print(one_by_one, acc.reduce_add())
```

```output
1.0 2.0
```

`unsafe_load` reads memory without a bounds check: an index past the end is undefined behavior,
not an error. Use it only where the loop's bounds prove every read is inside the list, as in
`total`.

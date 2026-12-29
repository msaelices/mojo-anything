# Python to Mojo: the traps that make recorded cases fail

What behaves differently between a Python original and its Mojo port, once each. Each `python` block prints
the `output` under it on Python 3.13, each `mojo` block on Mojo 1.3
(`tests/test_traps_guide.py` checks them all). The capability matrix (`docs/capabilities.md`)
has the full list, with probes; this guide is the porting view.

## Integer division and remainder

`//` and `%` round toward negative infinity in both, so negative operands agree. `/` does not:
on `Int` values it truncates (`-7 / 2` is -3; `//` gives -4); on literals it gives a float,
hiding the trap in a quick test. Int `//` or `%` by zero gives 0, and float `/ 0.0` gives `inf`
or `nan`, where Python raises `ZeroDivisionError`.

```python
a, b = -7, 2
print(-7 // 2, -7 % 2, 7 % -2, a / b)
try:
    a // 0
except ZeroDivisionError as e:
    print("ZeroDivisionError:", e)
```

```output
-4 1 -1 -3.5
ZeroDivisionError: integer division or modulo by zero
```

```mojo
def div(a: Int, b: Int) raises -> Float64:
    """Python's `/` on ints, exactly while both are at most 2**53 in size; beyond that the
    conversions round, and the port guards or the user accepts a known difference."""
    if b == 0:
        raise Error("ZeroDivisionError: division by zero")
    return Float64(a) / Float64(b)


def main() raises:
    var a: Int = -7
    var b: Int = 2
    print(-7 // 2, -7 % 2, 7 % -2, a / b, div(a, b))
    var zero: Int = 0
    var one: Float64 = 1.0
    print(a // zero, a % zero, one / Float64(zero))  # no error
```

```output
-4 1 -1 -3 -3.5
0 0 inf
```

## `round`

Both round halves to even, but Mojo's `round` returns a float (Python's an int), and
`round(x, n)` differs from Python's, which rounds the exact binary value. `Int(...)` on the
float gives a wrong number for NaN, infinities and anything beyond 64 bits, where Python raises
or returns a big int: check first.

```python
print(round(2.5), round(3.5), round(2.675, 2))
try:
    round(float("nan"))
except ValueError as e:
    print("ValueError:", e)
```

```output
2 4 2.67
ValueError: cannot convert float NaN to integer
```

```mojo
from std.math import isinf, isnan, nan


def to_int(x: Float64) raises -> Int:
    """`Int(x)` where Python's int(x) would raise, or need more than 64 bits."""
    if isnan(x):
        raise Error("ValueError: cannot convert float NaN to integer")
    if isinf(x):
        raise Error("OverflowError: cannot convert float infinity to integer")
    if x >= 9223372036854775808.0 or x < -9223372036854775808.0:
        raise Error("OverflowError: beyond 64 bits")
    return Int(x)


def main() raises:
    print(round(2.5), round(3.5), round(2.675, 2))
    print(to_int(round(2.5)))
    try:
        print(to_int(round(nan[DType.float64]())))
    except e:
        print(e)
```

```output
2.0 4.0 2.68
2
ValueError: cannot convert float NaN to integer
```

## Integers do not grow

Python's `int` has no size limit; Mojo's `Int` is 64 bits and wraps silently in `+`, `-`, `*`,
`**`, and `abs` of the most negative value. Guard where the original can exceed it, keep big
values in a `PythonObject` (a declared call into Python), or let the user accept the
`int-beyond-i64` known difference.

```python
print(2**62 * 4, -1 * -(2**63))
```

```output
18446744073709551616 9223372036854775808
```

```mojo
comptime LOWEST = -9223372036854775807 - 1  # the most negative Int


def mul(a: Int, b: Int) raises -> Int:
    # -1 times the most negative Int first: dividing it back by -1 would crash the process.
    if (a == -1 and b == LOWEST) or (b == -1 and a == LOWEST):
        raise Error("OverflowError: beyond 64 bits")
    var product = a * b
    if a != 0 and product // a != b:
        raise Error("OverflowError: beyond 64 bits")
    return product


def main() raises:
    var big: Int = 2**62
    print(big * 4)  # wrapped
    for pair in [(big, 4), (-1, LOWEST), (3, 5)]:
        try:
            print(mul(pair[0], pair[1]))
        except e:
            print(e)
```

```output
0
OverflowError: beyond 64 bits
OverflowError: beyond 64 bits
15
```

## Bytes are `UInt8`

A `bytes` crosses as a `List[UInt8]`, a `bytearray` as a `mut List[UInt8]`. Python's items are ints; Mojo's are `UInt8`, whose `+`,
`*` and `<<` wrap at 256 without an error. Widen each item with `Int(b)` before arithmetic, as a
checksum or a hash does.

```python
data = bytes([200, 100, 7])
print(data[0] + data[1], data[0] * 2, data[2] << 6, sum(data))
```

```output
300 400 448 307
```

```mojo
def main() raises:
    var data: List[UInt8] = [200, 100, 7]
    print(data[0] + data[1], data[0] * 2, data[2] << 6)  # wrapped at 256
    var total = 0
    for b in data:
        total += Int(b)
    print(Int(data[0]) + Int(data[1]), Int(data[0]) * 2, Int(data[2]) << 6, total)
```

```output
44 144 192
300 400 448 307
```

## Fused multiply-add

Python rounds `a * b + c` twice. `mojo build` and `mojo run` fuse it into one FMA instruction
by default (`--fp-mode contract=fast`), which rounds once: the last digit differs. bridge and
gate build ports with `--fp-mode contract=off`, which matches Python; pass it to any other build
or run of code that must agree with the original.

```python
r, g, b = 0.0, -0.5, 2.5
print(0.30 * r + 0.59 * g + 0.11 * b)
```

```output
-0.019999999999999962
```

```mojo
def main() raises:
    var r = Float64(atof("0.0"))
    var g = Float64(atof("-0.5"))
    var b = Float64(atof("2.5"))
    print(0.30 * r + 0.59 * g + 0.11 * b)  # fused: built without --fp-mode contract=off
```

```output
-0.019999999999999983
```

## `sum` of floats

Since Python 3.12, `sum()` adds floats with Neumaier's compensated summation: it carries the
rounding error of each addition and adds it back at the end. A plain loop rounds after every
addition and loses it. `py_sum` below matches CPython 3.12 and 3.13 bit for bit (infinities, NaN
and `-0.0` included) on a non-empty list of floats with no `start`. Outside that:

- `sum([])` is the int `0`, and `start=` is where the sum begins (`sum([-0.0], -0.0)` is `-0.0`).
- Ints change the result: leading ints are added exactly, as ints, until the first float; ints
  after it are added without compensation on 3.12 and 3.13, with it on 3.14; an int beyond 64
  bits stops the compensation for the rest of the list. A sum of ints only is exact, as before.
- Items of a `float` subclass get no compensation.
- `math.fsum` is the exact sum, rounded once, and missing from `std.math`: port an exact algorithm
  (raising `OverflowError` on an intermediate overflow and `ValueError` on `inf + -inf`, where
  `sum` gives `inf` and `nan`), or keep it a call into Python.

```python
xs = [1.0e16, 1.0, -1.0e16, 1.0]
loop = 0.0
for x in xs:
    loop += x
print(sum(xs), loop)
```

```output
2.0 1.0
```

```mojo
from std.math import isfinite


def py_sum(xs: List[Float64]) -> Float64:
    """CPython's sum() of floats: Neumaier's compensated summation."""
    var total = 0.0
    var c = 0.0
    for x in xs:
        var t = total + x
        if abs(total) >= abs(x):
            c += (total - t) + x
        else:
            c += (x - t) + total
        total = t
    if c != 0.0 and isfinite(c):
        total += c
    return total


def main() raises:
    var xs: List[Float64] = [1.0e16, 1.0, -1.0e16, 1.0]
    var loop = 0.0
    for x in xs:
        loop += x
    print(py_sum(xs), loop)
```

```output
2.0 1.0
```

## Strings are UTF-8

Python indexes, slices and measures strings by code point. Mojo strings are UTF-8 bytes: `len(s)`
and `s[i]` are refused; say which you mean. Positions Mojo returns, such as `s.find`'s, are byte
offsets, and `s.find` returns an `Optional`: `s.find(x) == -1` builds and is always false, so write
`s.find(x).or_else(-1)` where the original uses -1. A slice bound past the end, a negative one, or a
start past the end crashes the process, where Python clamps, counts from the end, or gives `""`:
slice through a helper.

```python
s = "héllo wörld"
print(len(s), s[1], s[1:3], len(s.encode()), s.find("w"))
print(s[1:100][:3], repr(s[3:1]), s[-5:-2])
```

```output
11 é él 13 6
éll '' wör
```

```mojo
def py_slice(s: String, start: Int, end: Int) -> String:
    """Python's s[start:end], by code point."""
    var n = s.count_codepoints()
    var a = start + n if start < 0 else start
    var b = end + n if end < 0 else end
    a = max(0, min(a, n))
    b = max(0, min(b, n))
    if a >= b:
        return ""
    return String(s[codepoint=a:b])


def main() raises:
    var s = "héllo wörld"
    print(s.count_codepoints(), s[codepoint=1], s[codepoint=1:3], s.byte_length(), s.find("w").or_else(-1))
    print(py_slice(py_slice(s, 1, 100), 0, 3), "'" + py_slice(s, 3, 1) + "'", py_slice(s, -5, -2))
```

```output
11 é él 13 7
éll '' wör
```

## Dict and set order

Both dicts keep insertion order. Sets differ: Python iterates a set in hash order, Mojo's `Set`
in insertion order. Where the output depends on set order the port cannot match it alone: sort
if the original sorts, or ask the user (a call into Python, or a known difference).

```python
d = {"b": 1, "a": 2}
print(list(d), list({10, 3, 7, 1, 100, 42}))
```

```output
['b', 'a'] [1, 3, 100, 42, 7, 10]
```

```mojo
from std.collections import Set


def main() raises:
    var d = Dict[String, Int]()
    d["b"] = 1
    d["a"] = 2
    var keys: List[String] = []
    for k in d.keys():
        keys.append(k)
    var s = Set[Int]()
    for x in [10, 3, 7, 1, 100, 42]:
        s.add(x)
    var items: List[String] = []
    for x in s:
        items.append(String(x))
    print(" ".join(keys))
    print(" ".join(items))
```

```output
b a
10 3 7 1 100 42
```

## Copies and negative indexes

Python shares a list on assignment; Mojo refuses the implicit copy: write `.copy()` where the
original copies, and take a reference where it shares. A Mojo copy is deep, Python's shallow:
inner lists are copied too, so code that shares them needs another design. `xs[-1]` is refused,
and a negative index computed at run time crashes the process.

```python
xs = [[1], [2], [3]]
ys = xs.copy()
ys.append([4])
ys[0].append(9)
print(len(xs), len(ys), xs[-1], xs[0])
```

```output
3 4 [3] [1, 9]
```

```mojo
def main() raises:
    var xs: List[List[Int]] = [[1], [2], [3]]
    var ys = xs.copy()
    ys.append([4])
    ys[0].append(9)
    print(len(xs), len(ys), xs[len(xs) - 1][0], len(xs[0]))  # xs[0] did not change
```

```output
3 4 3 1
```

## NaN and negative zero

Comparisons with NaN are false in both, and `-0.0` prints the same. `min` and `max` differ:
Python's return the first argument unless the other compares smaller (or larger), so NaN and
the sign of zero depend on argument order; Mojo's skip a NaN and order `-0.0` below `0.0`.

```python
n = float("nan")
print(n == n, -0.0, 0.0 == -0.0, min(n, 1.0), max(n, 1.0), min(0.0, -0.0), max(-0.0, 0.0))
```

```output
False -0.0 True nan nan 0.0 -0.0
```

```mojo
from std.math import nan


def py_min(a: Float64, b: Float64) -> Float64:
    return b if b < a else a  # Python's min(a, b)


def py_max(a: Float64, b: Float64) -> Float64:
    return b if b > a else a  # Python's max(a, b)


def main() raises:
    var n = nan[DType.float64]()
    print(n == n, -0.0, 0.0 == -0.0, min(n, 1.0), max(n, 1.0), min(0.0, -0.0), max(-0.0, 0.0))
    print(py_min(n, 1.0), py_max(n, 1.0), py_min(0.0, -0.0), py_max(-0.0, 0.0))
```

```output
False -0.0 True 1.0 1.0 -0.0 0.0
nan nan 0.0 -0.0
```

## Exceptions

A Mojo function raises one error type (`Error` unless declared `raises SomeType`), and a `try`
has one `except`: no catching by class, no hierarchy (`except LookupError` catching `KeyError`
becomes a test on the names). Put Python's exception name first in the message (bridge turns
`Error("ValueError: ...")` into `ValueError`), and branch on it. Standard library errors carry
no such name (`Int("abc")` raises "String is not convertible to integer..."): catch them and
raise the original's error and message. Where the message holds a value, Python writes its
`repr`: the example's `'` + s + `'` is right only for text without quotes, backslashes or
unprintable characters.

```python
def parse(s):
    if not s:
        raise ValueError("empty")
    return int(s)

for text in ["", "abc"]:
    try:
        parse(text)
    except ValueError as e:
        print("ValueError:", e)
```

```output
ValueError: empty
ValueError: invalid literal for int() with base 10: 'abc'
```

```mojo
def parse(s: String) raises -> Int:
    if s == "":
        raise Error("ValueError: empty")
    try:
        return Int(s)
    except:
        raise Error("ValueError: invalid literal for int() with base 10: '" + s + "'")


def main() raises:
    for text in ["", "abc"]:
        try:
            _ = parse(text)
        except e:
            var message = String(e)
            if message.startswith("ValueError:"):
                print(message)
            else:
                raise e^
```

```output
ValueError: empty
ValueError: invalid literal for int() with base 10: 'abc'
```

## Classes, hierarchies and mixed collections

Mojo has no classes: a class becomes a `struct` with declared fields, shared behavior a `trait`,
code over several kinds a function generic over the trait, and a list of mixed types a `List` of
a `Variant`. (A closed hierarchy of the unit's classes is the exception: bridge writes it as a
`union` with a struct per class and generates the dispatch (docs/hierarchies.md); write each struct's methods,
inherited ones included, on that struct's own fields, and `super().m()` as the copy bridge names
`m__Base`. Any other inheritance is a redesign, decided with the user.)

```python
class Square:
    def __init__(self, side):
        self.side = side

    def area(self):
        return self.side * self.side

items = [1, "a"]
print(sum(Square(s).area() for s in [2.0, 3.0]), [type(i).__name__ for i in items])
```

```output
13.0 ['int', 'str']
```

```mojo
from std.utils import Variant


trait Shape:
    def area(self) -> Float64:
        ...


@fieldwise_init
struct Square(Copyable, Shape):
    var side: Float64

    def area(self) -> Float64:
        return self.side * self.side


def total[T: Shape](shapes: List[T]) -> Float64:
    var t = 0.0
    for s in shapes:
        t += s.area()
    return t


comptime Item = Variant[Int, String]


def main() raises:
    var squares: List[Square] = [Square(2.0), Square(3.0)]
    var items: List[Item] = [Item(1), Item(String("a"))]
    var kinds: List[String] = []
    for item in items:
        kinds.append("int" if item.isa[Int]() else "str")
    print(total(squares), " ".join(kinds))
```

```output
13.0 int str
```

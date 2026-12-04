# Python to Mojo: the traps that make recorded cases fail

What behaves differently between a Python original and its Mojo port, once each. Every example
is checked: each `python` block prints the `output` under it on Python 3.13, each `mojo` block
on Mojo 1.2 (`tests/test_traps_guide.py` runs them all). The capability matrix
(`docs/capabilities.md`) has the full list, with probes; this guide is the porting view.

## Integer division and remainder

`//` and `%` round toward negative infinity in both, so negative operands agree. `/` does not:
on `Int` values it is integer division (on literals it gives a float, which hides the trap in a
quick test). Division by zero raises in Python and gives 0 in Mojo.

```python
a, b = 7, 2
print(-7 // 2, -7 % 2, 7 % -2, a / b)
try:
    a // 0
except ZeroDivisionError as e:
    print("ZeroDivisionError:", e)
```

```output
-4 1 -1 3.5
ZeroDivisionError: integer division or modulo by zero
```

```mojo
def div(a: Int, b: Int) raises -> Float64:
    if b == 0:
        raise Error("ZeroDivisionError: division by zero")
    return Float64(a) / Float64(b)  # Python's `/` on ints


def main() raises:
    var a: Int = 7
    var b: Int = 2
    print(-7 // 2, -7 % 2, 7 % -2, a / b, div(a, b))
    var zero: Int = 0
    print(a // zero, a % zero)  # no error
```

```output
-4 1 -1 3 3.5
0 0
```

## `round`

Both round halves to even, but Mojo's `round` returns a float where Python's returns an int, and
`round(x, n)` does not round like Python's (which rounds the exact binary value).

```python
print(round(2.5), round(3.5), round(2.675, 2))
```

```output
2 4 2.67
```

```mojo
def main() raises:
    print(round(2.5), round(3.5), round(2.675, 2))
    print(Int(round(2.5)))  # convert where Python gives an int
```

```output
2.0 4.0 2.68
2
```

## Integers do not grow

Python's `int` has no size limit; Mojo's `Int` is 64 bits and wraps silently. Guard where the
original can exceed it, or keep big values in a `PythonObject` (a declared call into Python), or
let the user accept the `int-beyond-i64` known difference.

```python
print(2**62 * 4)
```

```output
18446744073709551616
```

```mojo
def mul(a: Int, b: Int) raises -> Int:
    var product = a * b
    # Wrapped: dividing back fails, or -1 times the most negative Int gave it back.
    if a != 0 and (product // a != b or (a == -1 and b != 0 and product == b)):
        raise Error("OverflowError: beyond 64 bits")
    return product


def main() raises:
    var big: Int = 2**62
    print(big * 4)  # wrapped
    try:
        print(mul(big, 4))
    except e:
        print(e)
```

```output
0
OverflowError: beyond 64 bits
```

## Strings are UTF-8

Python indexes, slices and measures strings by code point. Mojo strings are UTF-8 bytes: `len(s)`
and `s[i]` are refused, and you say which you mean.

```python
s = "héllo"
print(len(s), s[1], s[1:3], len(s.encode()))
```

```output
5 é él 6
```

```mojo
def main() raises:
    var s = "héllo"
    print(s.count_codepoints(), s[codepoint=1], s[codepoint=1:3], s.byte_length())
```

```output
5 é él 6
```

## Dict and set order

Both dicts keep insertion order. Sets differ: Python iterates a set in hash order, Mojo's `Set`
in insertion order. Where the original's output depends on set order, the port cannot match it
by itself: sort if the original sorts, or ask the user (a call into Python, or a known
difference).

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
    var keys = String()
    for k in d.keys():
        keys += k + " "
    var s = Set[Int]()
    for x in [10, 3, 7, 1, 100, 42]:
        s.add(x)
    var items = String()
    for x in s:
        items += String(x) + " "
    print(keys)
    print(items)
```

```output
b a 
10 3 7 1 100 42 
```

## Copies and negative indexes

Python shares a list on assignment; Mojo refuses the implicit copy: write `.copy()` where the
original copies, and take a reference where it shares. `xs[-1]` is refused, and a negative index
computed at run time crashes the process.

```python
xs = [1, 2, 3]
ys = xs.copy()
ys.append(4)
print(len(xs), len(ys), xs[-1])
```

```output
3 4 3
```

```mojo
def main() raises:
    var xs: List[Int] = [1, 2, 3]
    var ys = xs.copy()
    ys.append(4)
    print(len(xs), len(ys), xs[len(xs) - 1])
```

```output
3 4 3
```

## NaN and negative zero

Comparisons with NaN are false in both, and `-0.0` prints the same. But `min` and `max` treat NaN
differently: Python's return whichever argument the comparisons leave, Mojo's skip the NaN.

```python
n = float("nan")
print(n == n, -0.0, 0.0 == -0.0, min(n, 1.0), max(1.0, n))
```

```output
False -0.0 True nan 1.0
```

```mojo
from std.math import isnan, nan


def py_min(a: Float64, b: Float64) -> Float64:
    return b if b < a else a  # Python's min(a, b)


def main() raises:
    var n = nan[DType.float64]()
    print(n == n, -0.0, 0.0 == -0.0, min(n, 1.0), max(1.0, n))
    print(py_min(n, 1.0), isnan(py_min(n, 1.0)))
```

```output
False -0.0 True 1.0 1.0
nan True
```

## Exceptions

A Mojo function raises one error type (`Error` unless declared `raises SomeType`), and a `try`
has one `except`: there is no catching by class. Put Python's exception name first in the
message (bridge turns `Error("ValueError: ...")` into `ValueError`), and branch on it.

```python
def parse(s):
    if not s:
        raise ValueError("empty")
    return int(s)

try:
    parse("")
except ValueError as e:
    print("ValueError:", e)
```

```output
ValueError: empty
```

```mojo
def parse(s: String) raises -> Int:
    if s == "":
        raise Error("ValueError: empty")
    return Int(s)


def main() raises:
    try:
        _ = parse("")
    except e:
        var message = String(e)
        if message.startswith("ValueError:"):
            print(message)
        else:
            raise e^
```

```output
ValueError: empty
```

## Classes, hierarchies and mixed collections

There are no classes: a class becomes a `struct` with declared fields, shared behavior a
`trait`, and code over several kinds a function generic over the trait. A list holding values of
different types becomes a `List` of a `Variant`. (`analyze` refuses inheritance: rewriting a
hierarchy is a redesign, decided with the user.)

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
    var kinds = String()
    for item in items:
        kinds += ("int " if item.isa[Int]() else "str ")
    print(total(squares), kinds)
```

```output
13.0 int str 
```

# C to Mojo: the traps that make recorded cases fail

What behaves differently between a C original and its Mojo port, once each. Each `c` block
prints the `output` under it compiled with the system's `cc` on Linux, and each
`mojo` block prints the `output` under it on Mojo 1.3 (`tests/test_c_traps_guide.py` checks them
all). The exported function's shape (`@export`, `abi("C")`, pointers with an untracked origin) is
in [docs/diff.md](../../../docs/diff.md#c-units-19); `analyze` on the `.c` file names the risks
of each function ([docs/analyze.md](../../../docs/analyze.md#c-units-20)); `bridge new unit.c`
writes the exports as stubs, and `bridge build` the library and header a C host links
([docs/bridge.md](../../../docs/bridge.md#c-units-18)). A C host runs no Mojo `main()`: a port that
needs Mojo's runtime (its thread pool, async tasks) calls `initialize_runtime()` (`std.runtime`)
first.

## Integer division and remainder

Both truncate `/` toward zero on sized ints (`Int32`, `UInt8`, ...). C's `%` keeps the sign of
the dividend; Mojo's `%` on ints rounds toward negative infinity, as Python's does. Spell C's
remainder as `a - (a / b) * b`. A division by zero (or `INT_MIN / -1`) is undefined in C: the
recording holds what the compiler made of it, and the port does not guess.

```c
#include <stdio.h>
int main(void) {
    int a = -7, b = 2;
    printf("%d %d %d\n", a / b, a % b, 7 % -2);
    return 0;
}
```

```output
-3 -1 1
```

```mojo
def main():
    var a: Int32 = -7
    var b: Int32 = 2
    var c: Int32 = 7
    var d: Int32 = -2
    print(a / b, a % b, a - (a / b) * b, c % d, c - (c / d) * d)
```

```output
-3 1 -1 -1 1
```

## Integer promotion

C computes on `int` at least: two `uint8_t` added give an `int`, 300. Mojo computes in the
operands' own type, so two `UInt8` wrap at 256. Widen first, where C would.

```c
#include <stdint.h>
#include <stdio.h>
int main(void) {
    uint8_t x = 200, y = 100;
    int sum = x + y;
    uint8_t kept = x + y;
    printf("%d %d %d\n", sum, kept, (uint8_t)~x);
    return 0;
}
```

```output
300 44 55
```

```mojo
def main():
    var x: UInt8 = 200
    var y: UInt8 = 100
    var sum = Int32(x) + Int32(y)
    print(sum, x + y, ~x)
```

```output
300 44 55
```

## Overflow and wrapping

Unsigned arithmetic wraps in both. Signed overflow is undefined in C, so the original's
recorded result is what its compiler made of it (often a wrap, sometimes a loop the optimizer
removed); Mojo's sized signed ints wrap. Where a recorded case overflows, compare the result,
not the C standard.

```c
#include <stdint.h>
#include <stdio.h>
int main(void) {
    uint32_t zero = 0;
    uint32_t big = 4000000000u;
    printf("%u %u\n", zero - 1, big * 2);
    return 0;
}
```

```output
4294967295 3705032704
```

```mojo
def main():
    var zero: UInt32 = 0
    var big: UInt32 = 4000000000
    var top = Int32.max
    print(zero - 1, big * 2, top + 1)
```

```output
4294967295 3705032704 -2147483648
```

## Signed against unsigned

C converts the signed side to unsigned before comparing, so `-1 < 1u` is false. Mojo refuses
to compare an `Int32` with a `UInt32`: the port picks the conversion, and picks C's.

```c
#include <stdio.h>
int main(void) {
    int minus = -1;
    unsigned one = 1;
    printf("%d %d\n", minus < one, minus < (int)one);
    return 0;
}
```

```output
0 1
```

```mojo
def main():
    var minus: Int32 = -1
    var one: UInt32 = 1
    print(UInt32(minus) < one, minus < Int32(one))
```

```output
False True
```

## Shifts

A right shift of a negative value is arithmetic with gcc and clang, and so is Mojo's on a signed
int. A shift by the type's width or more is undefined in C, and in Mojo too: a 32-bit
`one << width` with `width` 32 printed 64, 136 and 72 in three runs on Mojo 1.3, not 0 (a count
known at compile time; at run time x86 masks it, giving 1). A port guards
the count where the original's inputs can reach the width, and compares what the recording
holds there.

```c
#include <stdio.h>
int main(void) {
    int minus = -8;
    unsigned one = 1;
    printf("%d %u\n", minus >> 1, one << 31);
    return 0;
}
```

```output
-4 2147483648
```

```mojo
def main():
    var minus: Int32 = -8
    var one: UInt32 = 1
    print(minus >> 1, one << 31)
```

```output
-4 2147483648
```

## `char` may be signed

A plain `char` is signed on x86-64 Linux and unsigned on arm64 Linux; the recording says which
(`char` in recording.json). Mojo's `c_char` follows the target's `char`: `Int8` on x86-64, `UInt8`
on arm64 Linux. A byte above 127 read as a signed `char` is negative, so a comparison with `200`
is false there. Read bytes as `UInt8` and compare against byte values, whatever `char` is.

```c
#include <stdio.h>
int main(void) {
    signed char c = (signed char)200;
    unsigned char u = 200;
    printf("%d %d\n", c, u);
    return 0;
}
```

```output
-56 200
```

```mojo
def main():
    var c = Int8(UInt8(200))  # what `c_char` holds on x86-64
    var u: UInt8 = 200
    print(c, u)
```

```output
-56 200
```

## Strings end at NUL

A `const char *` ends at its first zero byte, and its bytes need not be UTF-8. Walk it byte by
byte through the pointer, as the original does; never build a `String` from it to iterate code
points (a byte that is not UTF-8 is not a character there).

```c
#include <stdio.h>
#include <string.h>
int main(void) {
    const char *s = "ab\0cd";
    printf("%zu %d\n", strlen(s), (unsigned char)"\xff"[0]);
    return 0;
}
```

```output
2 255
```

```mojo
from std.ffi import c_char


def length(s: ImmPointer[c_char, _]) -> Int:
    var n = 0
    while s.unsafe_offset(n)[] != 0:
        n += 1
    return n


def main():
    var bytes: List[c_char] = [97, 98, 0, 99, 100, 0]
    var high: List[UInt8] = [255, 0]
    print(length(bytes.unsafe_ptr()), high[0])
```

```output
2 255
```

## Buffers belong to the caller

A buffer and its length come from the caller, who owns them: the port writes inside
`[0, len)`, never before or past it (gate's buffers sit between guard pages), and keeps no
pointer after it returns. An out-pointer (`int *out`) is written only where the original writes
it: an untouched out-cell is part of the recorded result.

```c
#include <stddef.h>
#include <stdio.h>
void fill(unsigned char *buf, size_t len) {
    for (size_t i = 0; i < len; i++)
        buf[i] = (unsigned char)(i * 7 + 1);
}
int main(void) {
    unsigned char buf[4] = {9, 9, 9, 9};
    fill(buf, 3);
    printf("%d %d %d %d\n", buf[0], buf[1], buf[2], buf[3]);
    return 0;
}
```

```output
1 8 15 9
```

```mojo
def fill(buf: MutPointer[UInt8, _], len: UInt):
    for i in range(Int(len)):
        buf.unsafe_offset(i)[] = UInt8((i * 7 + 1) & 255)


def main():
    var buf: List[UInt8] = [9, 9, 9, 9]
    fill(buf.unsafe_ptr(), 3)
    print(buf[0], buf[1], buf[2], buf[3])
```

```output
1 8 15 9
```

## Struct layout

A struct crosses by value when its fields are scalars laid out in order with natural alignment
(record checks the layout against the compiler). Declare the Mojo struct with the same fields in
the same order and widths: the padding then matches.

```c
#include <stdint.h>
#include <stdio.h>
typedef struct { int8_t tag; int32_t value; int16_t extra; } item;
int main(void) {
    printf("%zu %zu\n", sizeof(item), _Alignof(item));
    return 0;
}
```

```output
12 4
```

```mojo
from std.sys import align_of, size_of


@fieldwise_init
struct item(TrivialRegisterPassable):
    var tag: Int8
    var value: Int32
    var extra: Int16


def main():
    print(size_of[item](), align_of[item]())
```

```output
12 4
```

## `errno` is a result

A call's `errno` is recorded and compared: set it where the original sets it, to the same
value, and nowhere else (it is 0 before each call). Mojo reaches it through glibc's
`__errno_location` (`__error` on macOS).

```c
#include <errno.h>
#include <stdio.h>
int main(void) {
    errno = EDOM;
    printf("%d\n", errno);
    return 0;
}
```

```output
33
```

```mojo
from std.ffi import c_int, external_call

comptime EDOM = 33


def main():
    external_call[
        "__errno_location", MutPointer[c_int, MutUnsafeUntrackedOrigin]
    ]()[] = EDOM
    print(
        external_call[
            "__errno_location", MutPointer[c_int, MutUnsafeUntrackedOrigin]
        ]()[]
    )
```

```output
33
```

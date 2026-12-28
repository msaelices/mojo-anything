# A port of tests/fixtures/c/checks.c (#19): diff builds it as a shared library and calls it
# through the same worker that recorded the original.
from std.ffi import c_char, c_int, external_call

comptime EDOM = 33


@export("add")
def add(a: Int32, b: Int32) abi("C") -> Int32:
    return a + b


@export("adler32")
def adler32(
    data: ImmPointer[UInt8, ImmUnsafeUntrackedOrigin], n: UInt
) abi("C") -> UInt32:
    var a: UInt32 = 1
    var b: UInt32 = 0
    for i in range(Int(n)):
        a = (a + UInt32(data.unsafe_offset(i)[])) % 65521
        b = (b + a) % 65521
    return (b << 16) | a


@export("count_vowels")
def count_vowels(
    s: ImmPointer[c_char, ImmUnsafeUntrackedOrigin]
) abi("C") -> UInt:
    var n: UInt = 0
    var i = 0
    while s.unsafe_offset(i)[] != 0:
        var c = s.unsafe_offset(i)[]
        if c == 97 or c == 101 or c == 105 or c == 111 or c == 117:
            n += 1
        i += 1
    return n


@export("upper")
def upper(buf: MutPointer[UInt8, MutUnsafeUntrackedOrigin], n: UInt) abi("C"):
    for i in range(Int(n)):
        var c = buf.unsafe_offset(i)[]
        if c >= 97 and c <= 122:
            buf.unsafe_offset(i)[] = c - 32


@export("divide")
def divide(
    a: c_int, b: c_int, out_: MutPointer[c_int, MutUnsafeUntrackedOrigin]
) abi("C") -> c_int:
    if b == 0:
        external_call[
            "__errno_location", MutPointer[c_int, MutUnsafeUntrackedOrigin]
        ]()[] = EDOM
        return -1
    out_[] = a / b  # an integer `/` truncates, as C's does
    return 0


@fieldwise_init
struct point(TrivialRegisterPassable):
    var x: Int32
    var y: Int32


@export("flip")
def flip(p: point) abi("C") -> point:
    return point(p.y, p.x)


@export("hashed")
def hashed(a: UInt32) abi("C") -> UInt32:
    return a * 31

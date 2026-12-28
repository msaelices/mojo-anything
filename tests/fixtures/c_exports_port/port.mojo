# A port of tests/fixtures/c/exports/shapes.c (#18), from the stubs `bridge new` wrote: each function is exported under the original's C name, with the C
# calling convention. A C host runs no Mojo main(): a function that uses the runtime's thread
# pool (parallelize) calls `initialize_runtime()` (std.runtime) first. An `abi("C")` function
# cannot raise: report errors as the original does (a return code, errno).
from std.ffi import c_char, c_double, c_int, c_size_t, c_ssize_t


# C's `vec`: the same fields in the same order.
@fieldwise_init
struct vec(TrivialRegisterPassable):
    var x: Int32
    var y: Int32


# C's `struct box`: the same fields in the same order.
@fieldwise_init
struct box(TrivialRegisterPassable):
    var w: c_double
    var h: c_double


comptime ZERO: StaticString = "zero"
comptime ONE: StaticString = "one"


@export("mix")
def mix(a: UInt32, ref_: UInt8) abi("C") -> UInt32:
    return a * 31 + UInt32(
        ref_
    )  # UInt32 wraps, as C's unsigned arithmetic does


@export("vadd")
def vadd(a: vec, b: vec) abi("C") -> vec:
    return vec(a.x + b.x, a.y + b.y)


@export("area")
def area(b: box) abi("C") -> c_double:
    return b.w * b.h


@export("name_of")
def name_of(
    code: c_int,
) abi("C") -> Optional[ImmPointer[c_char, ImmUnsafeUntrackedOrigin]]:
    if code == 0:
        return (
            ZERO.unsafe_ptr()
            .unsafe_bitcast[c_char]()
            .unsafe_origin_cast[ImmUnsafeUntrackedOrigin]()
        )
    if code == 1:
        return (
            ONE.unsafe_ptr()
            .unsafe_bitcast[c_char]()
            .unsafe_origin_cast[ImmUnsafeUntrackedOrigin]()
        )
    return None


@export("count_set")
def count_set(
    data: ImmPointer[UInt8, ImmUnsafeUntrackedOrigin], len: c_size_t
) abi("C") -> c_ssize_t:
    var n: c_ssize_t = 0
    for i in range(Int(len)):
        if data.unsafe_offset(i)[] != 0:
            n += 1
    return n


@export("split")
def split(
    x: Int32, out_: MutPointer[Int32, MutUnsafeUntrackedOrigin]
) abi("C") -> Bool:
    if x < 0:
        return False
    out_[] = x * 2
    return True

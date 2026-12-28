from std.ffi import c_int, external_call

comptime EDOM = 33


@export("half")
def half(x: c_int) abi("C") -> c_int:
    if x % 2 != 0:
        external_call[
            "__errno_location", MutPointer[c_int, MutUnsafeUntrackedOrigin]
        ]()[] = EDOM
        return -1
    return x / 2  # an integer `/` truncates, as C's does


@export("fill")
def fill(buf: MutPointer[UInt8, MutUnsafeUntrackedOrigin], n: UInt) abi("C"):
    for i in range(Int(n)):
        buf.unsafe_offset(i)[] = UInt8((i * 7 + 1) & 255)


@export("triple")
def triple(x: UInt32) abi("C") -> UInt32:
    return 3 * x

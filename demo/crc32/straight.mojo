# Step 1 of the demo, the straight port, kept for the README's timings (step 2, slicing-by-8, is
# port/port.mojo). Build it as port.mojo builds: mojo build straight.mojo --emit shared-lib.
from std.builtin.globals import global_constant
from std.ffi import c_size_t

# The reflected polynomial: x^32+x^26+x^23+x^22+x^16+x^12+x^11+x^10+x^8+x^7+x^5+x^4+x^2+x+1.
comptime POLY: UInt32 = 0xEDB88320


def _table() -> Array[UInt32, 256]:
    """The original's `crc32_tab`: entry n is n's CRC register after eight shift/xor steps.
    """
    var t = Array[UInt32, 256](fill=0)
    for n in range(256):
        var c = UInt32(n)
        for _ in range(8):
            c = (c >> 1) ^ (POLY if c & 1 else 0)
        t[n] = c
    return t^


comptime TABLE = _table()


@export("crc32_raw")
def crc32_raw(
    buf: ImmPointer[UInt8, ImmUnsafeUntrackedOrigin],
    size: c_size_t,
    crc: UInt32,
) abi("C") -> UInt32:
    ref table = global_constant[TABLE]()  # in static memory, as the original's
    var c = crc
    for i in range(Int(size)):
        c = table[Int((c ^ UInt32(buf.unsafe_offset(i)[])) & 0xFF)] ^ (c >> 8)
    return c


@export("crc32")
def crc32(
    buf: ImmPointer[UInt8, ImmUnsafeUntrackedOrigin], size: c_size_t
) abi("C") -> UInt32:
    return crc32_raw(buf, size, ~UInt32(0)) ^ ~UInt32(0)

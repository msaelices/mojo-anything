# A port of crc32.c (Gary S. Brown's CRC-32, from FreeBSD): each function is exported under the
# original's C name, with the C calling convention.
#
# The original takes one byte per step through a 256-entry table. This port takes eight
# (slicing-by-8, Intel's method): table k gives the register's change from a byte that still has
# k more bytes to pass through, so the eight bytes' changes are looked up independently and
# xored together. `_word` puts byte j in bits 8j by shifts, as `crc ^ byte` lines them up in the
# original, so the result does not depend on the host's byte order (a plain 32-bit load would).
from std.builtin.globals import global_constant
from std.ffi import c_size_t

# The reflected polynomial: x^32+x^26+x^23+x^22+x^16+x^12+x^11+x^10+x^8+x^7+x^5+x^4+x^2+x+1.
comptime POLY: UInt32 = 0xEDB88320
comptime SLICES = 8


def _tables() -> Array[UInt32, 256 * SLICES]:
    """Table 0 is the original's `crc32_tab`: entry n is n's register after eight shift/xor steps.
    Table k, entry n: table k-1's entry run through eight more steps of a zero byte.
    """
    var t = Array[UInt32, 256 * SLICES](fill=0)
    for n in range(256):
        var c = UInt32(n)
        for _ in range(8):
            c = (c >> 1) ^ (POLY if c & 1 else 0)
        t[n] = c
    for k in range(1, SLICES):
        for n in range(256):
            var prev = t[(k - 1) * 256 + n]
            t[k * 256 + n] = (prev >> 8) ^ t[Int(prev & 0xFF)]
    return t^


comptime TABLES = _tables()


@always_inline
def _word(p: ImmPointer[UInt8, ImmUnsafeUntrackedOrigin], at: Int) -> UInt32:
    """Four bytes from `at`, the first in the low bits."""
    return (
        UInt32(p.unsafe_offset(at)[])
        | (UInt32(p.unsafe_offset(at + 1)[]) << 8)
        | (UInt32(p.unsafe_offset(at + 2)[]) << 16)
        | (UInt32(p.unsafe_offset(at + 3)[]) << 24)
    )


@export("crc32_raw")
def crc32_raw(
    buf: ImmPointer[UInt8, ImmUnsafeUntrackedOrigin],
    size: c_size_t,
    crc: UInt32,
) abi("C") -> UInt32:
    # The tables in static memory, as the original's.
    ref t = global_constant[TABLES]()
    # No buffer reaches 2^63 bytes (where Int(size) would go negative): both sides are undefined
    # long before, reading past the end of memory.
    var n = Int(size)
    var c = crc
    var i = 0
    while i + SLICES <= n:
        var lo = c ^ _word(buf, i)
        var hi = _word(buf, i + 4)
        c = (
            t[7 * 256 + Int(lo & 0xFF)]
            ^ t[6 * 256 + Int((lo >> 8) & 0xFF)]
            ^ t[5 * 256 + Int((lo >> 16) & 0xFF)]
            ^ t[4 * 256 + Int(lo >> 24)]
            ^ t[3 * 256 + Int(hi & 0xFF)]
            ^ t[2 * 256 + Int((hi >> 8) & 0xFF)]
            ^ t[1 * 256 + Int((hi >> 16) & 0xFF)]
            ^ t[Int(hi >> 24)]
        )
        i += SLICES
    while i < n:  # the last bytes, one at a time, as the original
        c = t[Int((c ^ UInt32(buf.unsafe_offset(i)[])) & 0xFF)] ^ (c >> 8)
        i += 1
    return c


@export("crc32")
def crc32(
    buf: ImmPointer[UInt8, ImmUnsafeUntrackedOrigin], size: c_size_t
) abi("C") -> UInt32:
    return crc32_raw(buf, size, ~UInt32(0)) ^ ~UInt32(0)

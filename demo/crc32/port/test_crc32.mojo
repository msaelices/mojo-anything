from std.builtin.globals import global_constant
from std.testing import TestSuite, assert_equal

from port import TABLES, crc32, crc32_raw


def _crc(s: StaticString) -> UInt32:
    return crc32(
        s.unsafe_ptr().unsafe_origin_cast[ImmUnsafeUntrackedOrigin](),
        UInt(s.byte_length()),
    )


def test_the_check_value() raises:
    # CRC-32's published check: the CRC of the nine ASCII digits.
    assert_equal(_crc("123456789"), 0xCBF43926)
    assert_equal(_crc(""), 0)


def test_the_table_is_the_original_s() raises:
    # A few entries of the original's crc32_tab, as it spells them.
    ref t = global_constant[TABLES]()
    assert_equal(t[0], 0x00000000)
    assert_equal(t[1], 0x77073096)
    assert_equal(t[128], 0xEDB88320)
    assert_equal(t[255], 0x2D02EF8D)


def test_crc32_raw_chains() raises:
    # Two calls, the second starting from the first's register, are one call over both parts.
    comptime S: StaticString = "The quick brown fox jumps over the lazy dog"
    var p = S.unsafe_ptr().unsafe_origin_cast[ImmUnsafeUntrackedOrigin]()
    var n = S.byte_length()
    var whole = crc32_raw(p, UInt(n), ~UInt32(0))
    for k in range(n + 1):
        var first = crc32_raw(p, UInt(k), ~UInt32(0))
        assert_equal(crc32_raw(p.unsafe_offset(k), UInt(n - k), first), whole)


def _bytewise(
    p: ImmPointer[UInt8, ImmUnsafeUntrackedOrigin], n: Int, crc: UInt32
) -> UInt32:
    """The original's loop: one byte per step through table 0."""
    ref t = global_constant[TABLES]()
    var c = crc
    for i in range(n):
        c = t[Int((c ^ UInt32(p.unsafe_offset(i)[])) & 0xFF)] ^ (c >> 8)
    return c


def test_eight_bytes_a_step_is_the_original_s_loop() raises:
    # Every length up to 80 (whole steps, and 1 to 7 bytes left over), at every start offset in
    # a step, from a few registers, over bytes that use every table entry.
    var data = List[UInt8](length=96, fill=0)
    var x: UInt32 = 0x9E3779B9
    for i in range(96):
        x = x * 1664525 + 1013904223
        data[i] = UInt8(x >> 24)
    data[0] = 0xFF
    data[1] = 0x00
    var p = (
        data.unsafe_ptr()
        .unsafe_mut_cast[False]()
        .unsafe_origin_cast[ImmUnsafeUntrackedOrigin]()
    )
    for start in range(8):
        for n in range(81):
            for crc in [UInt32(0), ~UInt32(0), UInt32(0x12345678)]:
                assert_equal(
                    crc32_raw(p.unsafe_offset(start), UInt(n), crc),
                    _bytewise(p.unsafe_offset(start), n, crc),
                )
    _ = data^  # read through `p`, an untracked pointer, up to here


def main() raises:
    TestSuite.discover_tests[__functions_in_module()]().run()

# The port's own tests: the original's doctests, and code points where bytes would differ.
from std.random import random_ui64, seed
from std.testing import TestSuite, assert_equal

from port import adler32


def test_the_originals_doctests() raises:
    assert_equal(adler32("Algorithms"), 363791387)
    assert_equal(adler32("go adler em all"), 708642122)


def test_empty_is_one() raises:
    assert_equal(adler32(""), 1)


def test_code_points_not_bytes() raises:
    # "é" is one code point, 233; its UTF-8 bytes (195, 169) would give another sum.
    assert_equal(adler32("é"), (234 << 16) | 234)
    # The largest code point: 1114111 % 65521 = 254, plus the initial 1.
    assert_equal(adler32("\U0010FFFF"), (255 << 16) | 255)


def _straight(cps: List[UInt32]) -> Int:
    """The original's method: both sums modulo 65521 after every code point."""
    var a = 1
    var b = 0
    for cp in cps:
        a = (a + Int(cp)) % 65521
        b = (b + a) % 65521
    return (b << 16) | a


def _text(cps: List[UInt32]) -> String:
    var s = String()
    for cp in cps:
        s += String(Codepoint(unsafe_unchecked_codepoint=cp))
    return s^


def test_chunked_simd_sums_agree_with_the_straight_loop() raises:
    # Lengths around the SIMD width and the 4096-value chunks; ASCII, code points up to 255,
    # and code points up to the largest (surrogates left out: a String cannot hold them).
    seed(62)
    var lengths: List[Int] = [
        0,
        1,
        3,
        4,
        5,
        7,
        8,
        9,
        4095,
        4096,
        4097,
        8191,
        8193,
        20000,
    ]
    var tops: List[UInt64] = [0x7F, 0xFF, 0x10FFFF]
    for n in lengths:
        for top in tops:
            var cps = List[UInt32]()
            for _ in range(n):
                var cp = random_ui64(0, top)
                if cp >= 0xD800 and cp <= 0xDFFF:
                    cp = 0x10FFFF
                cps.append(UInt32(cp))
            assert_equal(adler32(_text(cps)), _straight(cps))


def test_the_largest_code_point_repeated_does_not_wrap() raises:
    var cps = List[UInt32](length=12289, fill=0x10FFFF)
    assert_equal(adler32(_text(cps)), _straight(cps))


def main() raises:
    TestSuite.discover_tests[__functions_in_module()]().run()

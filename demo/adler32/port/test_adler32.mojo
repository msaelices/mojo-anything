# The port's own tests: the original's doctests, and code points where bytes would differ.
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


def main() raises:
    TestSuite.discover_tests[__functions_in_module()]().run()

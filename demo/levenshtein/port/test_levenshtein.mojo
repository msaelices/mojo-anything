# The port's own tests: the original's doctests, and code points where bytes would differ.
from std.testing import TestSuite, assert_equal

from port import levenshtein_distance, levenshtein_distance_optimized


def test_the_originals_doctests() raises:
    assert_equal(levenshtein_distance("planet", "planetary"), 3)
    assert_equal(levenshtein_distance("", "test"), 4)
    assert_equal(levenshtein_distance("book", "back"), 2)
    assert_equal(levenshtein_distance("book", "book"), 0)
    assert_equal(levenshtein_distance("test", ""), 4)
    assert_equal(levenshtein_distance("", ""), 0)
    assert_equal(levenshtein_distance("orchestration", "container"), 10)


def test_the_optimized_one_agrees() raises:
    assert_equal(levenshtein_distance_optimized("kitten", "sitting"), 3)
    assert_equal(
        levenshtein_distance_optimized("orchestration", "container"), 10
    )
    assert_equal(levenshtein_distance_optimized("", "abc"), 3)


def test_code_points_not_bytes() raises:
    # "é" is two bytes, one code point: one substitution, as in Python.
    assert_equal(levenshtein_distance("café", "cafe"), 1)
    assert_equal(levenshtein_distance("🙂", "👍"), 1)
    assert_equal(levenshtein_distance("漢字", "かな"), 2)
    # A combining accent is a code point of its own: one insertion.
    assert_equal(levenshtein_distance("é", "e"), 1)


def main() raises:
    TestSuite.discover_tests[__functions_in_module()]().run()

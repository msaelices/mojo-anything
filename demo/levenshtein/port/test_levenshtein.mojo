# The port's own tests: the original's doctests, and code points where bytes would differ.
from std.random import random_ui64, seed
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


def _table(a: List[UInt32], b: List[UInt32]) -> Int:
    """The original's method: the whole table, one row at a time."""
    var previous = List[Int](capacity=len(b) + 1)
    for j in range(len(b) + 1):
        previous.append(j)
    var current = List[Int](length=len(b) + 1, fill=0)
    for i in range(len(a)):
        current[0] = i + 1
        for j in range(len(b)):
            var cost = 0 if a[i] == b[j] else 1
            current[j + 1] = min(
                previous[j + 1] + 1, current[j] + 1, previous[j] + cost
            )
        swap(previous, current)
    return previous[len(b)]


def _word(length: Int, alphabet: Int) -> List[UInt32]:
    var out = List[UInt32]()
    for _ in range(length):
        var k = Int(random_ui64(0, UInt64(alphabet - 1)))
        # Even k: from "a" up, ASCII, or 128 to 135 past 32 letters (the array rows);
        # odd k: beyond 255 (the dictionary rows).
        out.append(UInt32(97 + k) if k % 2 == 0 else UInt32(0x1F600 + k))
    return out^


def _text(cps: List[UInt32]) -> String:
    var s = String()
    for cp in cps:
        s += String(Codepoint(unsafe_unchecked_codepoint=cp))
    return s^


def test_the_bit_parallel_distance_agrees_with_the_table() raises:
    # Lengths around the 64-cell blocks (63, 64, 65, 129), small and large alphabets.
    seed(16)
    var lengths: List[Int] = [0, 1, 7, 63, 64, 65, 129]
    for la in lengths:
        for lb in lengths:
            for alphabet in [2, 5, 40]:
                var a = _word(la, alphabet)
                var b = _word(lb, alphabet)
                assert_equal(
                    levenshtein_distance(_text(a), _text(b)), _table(a, b)
                )


def test_many_distinct_code_points_take_the_table() raises:
    # 4200 distinct code points in both (11 is coprime to 4200): past the shared first one,
    # the match table would take 4200 rows of 66 words, over its limit, so the original's
    # method runs; it must give the same distance.
    var a = List[UInt32]()
    var b = List[UInt32]()
    for i in range(4200):
        a.append(UInt32(0x4E00 + i))
        b.append(UInt32(0x4E00 + (i * 11) % 4200))
    assert_equal(levenshtein_distance(_text(a), _text(b)), _table(a, b))


def main() raises:
    TestSuite.discover_tests[__functions_in_module()]().run()

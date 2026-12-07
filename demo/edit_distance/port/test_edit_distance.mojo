# Tests of the EditDistance port: the original's doctests, code points, and the table each method
# leaves behind (part of the instance's state).
from std.testing import TestSuite, assert_equal, assert_true

from port import EditDistance


def test_doctests() raises:
    var e = (
        EditDistance()
    )  # a mutating method needs a variable, not a temporary
    assert_equal(e.min_dist_top_down("intention", "execution"), 5)
    assert_equal(e.min_dist_top_down("intention", ""), 9)
    assert_equal(e.min_dist_top_down("", ""), 0)
    assert_equal(e.min_dist_bottom_up("intention", "execution"), 5)
    assert_equal(e.min_dist_bottom_up("intention", ""), 9)
    assert_equal(e.min_dist_bottom_up("", ""), 0)


def test_code_points_not_bytes() raises:
    var e = EditDistance()
    assert_equal(
        e.min_dist_bottom_up("café", "cafe"), 1
    )  # é is two bytes, one code point
    assert_equal(
        e.min_dist_top_down("😀", ""), 1
    )  # one code point each, unequal
    assert_equal(
        e.min_dist_bottom_up("é", "é"), 2
    )  # a combining accent is its own
    assert_equal(e.min_dist_top_down("日本語", "日本"), 1)


def test_the_table_left_behind() raises:
    var e = EditDistance()
    _ = e.min_dist_bottom_up("ab", "b")
    assert_equal(len(e.dp), 3)
    assert_equal(len(e.dp[0]), 2)
    assert_equal(e.dp[2][1], 1)
    assert_equal(e.word1, "ab")
    # The top-down method fills only the cells its recursion reaches; the rest stay -1.
    _ = e.min_dist_top_down("ab", "ab")
    assert_equal(e.dp[1][1], 0)
    assert_equal(e.dp[0][1], -1)
    assert_equal(e.dp[0][0], 0)


def test_both_methods_agree() raises:
    var words: List[String] = [
        "",
        "a",
        "kitten",
        "sitting",
        "flaw",
        "lawn",
        "naïve",
        "日本",
    ]
    for a in words:
        for b in words:
            var e = EditDistance()
            assert_true(e.min_dist_top_down(a, b) == e.min_dist_bottom_up(a, b))


def test_long_words_do_not_overflow_the_stack() raises:
    # The original's recursion goes one level per code point; the port keeps its own stack.
    var e = EditDistance()
    assert_equal(e.min_dist_top_down(String("a") * 50000, "b"), 50000)


def main() raises:
    TestSuite.discover_tests[__functions_in_module()]().run()

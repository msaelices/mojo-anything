# Tests of the BinaryHeap port: the repository's own unit tests (tests/test_heap.py), Python's
# indexing (from the end, IndexError out of range), and heap order over many calls.
from std.testing import TestSuite, assert_equal, assert_raises, assert_true

from std.python import PythonObject

from port import BinaryHeap


def _six() raises -> BinaryHeap:
    var h = BinaryHeap()
    for v in [4, 50, 7, 55, 90, 87]:
        h.insert(v)
    return h^


def test_insert() raises:
    var h = _six()
    h.insert(2)
    assert_equal(h.heap, [0, 2, 50, 4, 55, 90, 87, 7])
    assert_equal(h.current_size, 7)


def test_remove_min() raises:
    var h = _six()
    assert_equal(h.remove_min(), 4)
    assert_equal(h.heap, [0, 7, 50, 87, 55, 90])
    assert_equal(h.current_size, 5)


def test_an_empty_heap_raises_index_error() raises:
    var h = BinaryHeap()
    with assert_raises(contains="IndexError: list index out of range"):
        _ = h.remove_min()


def test_negative_positions_read_from_the_end() raises:
    var h = _six()
    # 2 * -1 + 1 > 6 is false: Python compares heap[-2] and heap[-1], 90 and 87.
    assert_equal(Int(py=h.min_child(-1)), -1)
    with assert_raises(contains="IndexError: list index out of range"):
        _ = h.min_child(-4)  # heap[-8] in a list of 7
    with assert_raises(contains="IndexError: cannot fit 'int'"):
        _ = h.min_child(-(2**62) - 1)  # 2 * index is beyond 64 bits


def test_min_child_past_64_bits_is_a_python_int() raises:
    var h = _six()
    assert_equal(Int(py=h.min_child(2**62 - 1)), 2**63 - 2)
    assert_true(h.min_child(2**62) == PythonObject(2) ** 63)
    assert_true(h.min_child(2**63 - 1) == PythonObject(2) ** 64 - 2)


def test_sizes_at_the_64_bit_limits() raises:
    # States only a caller setting current_size reaches; Python's ints have no limit.
    var h = BinaryHeap()
    h.current_size = Int.min
    assert_equal(Int(py=h.min_child(0)), 0)  # 2 * 0 + 1 > -2**63
    var g = _six()
    g.current_size = Int.max
    with assert_raises(contains="IndexError: cannot fit 'int'"):
        g.insert(1)


def test_sorted_out_of_many_calls() raises:
    var h = BinaryHeap()
    var x = 12345
    for _ in range(2000):
        x = (x * 1103515245 + 12345) % 2147483648
        h.insert(x % 20001 - 10000)
    var last = -10001
    for _ in range(2000):
        var v = h.remove_min()
        assert_true(v >= last)
        last = v
    assert_equal(h.heap, [0])


def main() raises:
    TestSuite.discover_tests[__functions_in_module()]().run()

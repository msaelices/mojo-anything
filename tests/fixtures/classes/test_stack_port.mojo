from std.testing import TestSuite, assert_equal

from port import Stack


def test_push_pop() raises:
    var s = Stack()
    s.push(3)
    s.push(4)
    assert_equal(s.pop(), 4)
    assert_equal(s.__len__(), 1)


def main() raises:
    TestSuite.discover_tests[__functions_in_module()]().run()

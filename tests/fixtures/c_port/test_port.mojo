# The port's own tests: gate runs them (test_*.mojo in the port folder).
from std.testing import TestSuite, assert_equal

from port import add, hashed


def test_add() raises:
    assert_equal(add(2, 3), 5)
    assert_equal(add(-4, 4), 0)


def test_hashed() raises:
    assert_equal(hashed(2), 62)


def main() raises:
    TestSuite.discover_tests[__functions_in_module()]().run()

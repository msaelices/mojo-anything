from std.testing import assert_equal, TestSuite


def test_int_arithmetic() raises:
    assert_equal(2 + 2, 4)


def main() raises:
    TestSuite.discover_tests[__functions_in_module()]().run()

# The port's own tests, as gate requires; every kit port carries them. Only what every row's port
# keeps right is tested, so a row is refused by the check it names, not by these.
from std.testing import assert_equal, TestSuite
from port import add, shout


def test_add() raises:
    assert_equal(add(2, 3), 5)


def test_shout() raises:
    assert_equal(shout("hey"), "HEY!")


def main() raises:
    TestSuite.discover_tests[__functions_in_module()]().run()

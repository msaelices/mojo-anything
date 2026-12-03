"""A test suite of the textkit fixture, run by `record --from-tests` (not by this repo's tests)."""

import io

import pytest
from textkit import add, divide, slugify

import textkit


def test_slugify():
    assert slugify("Hello World") == "hello-world"
    assert slugify("Hello World", sep="_") == "hello_world"
    assert slugify("Hello World", max_length=None) == "hello-world"  # an explicit None, kept as passed


def test_add_through_the_module():
    assert textkit.divide(6, 3) == 2.0


def test_many_adds():
    for i in range(5000):
        assert add(i, 1) == i + 1


def test_divide_by_zero():
    with pytest.raises(ZeroDivisionError):
        divide(1, 0)


def test_unrecordable_arguments():
    loop = []
    loop.append(loop)
    for weird in (len, io.StringIO("x"), loop, object()):
        with pytest.raises(Exception):
            add(weird, 1)


def test_through_a_conftest_fixture(divider):
    assert divider(9, 3) == 3.0

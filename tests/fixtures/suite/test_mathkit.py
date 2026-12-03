"""A test suite of the mathkit fixture, run by `record --from-tests` (not by this repo's tests)."""

from mathkit import depth, fib, ident


def test_deep_recursion_still_works():
    assert depth(700) == 700


def test_fib():
    assert fib(10) == 55


def test_many_strings_in_set_order():
    # The order of a set of strings depends on hash randomization.
    for s in {f"s{i}" for i in range(300)}:
        assert ident(s) == s


def test_overlapping_threads_leave_the_recursion_limit_alone():
    import sys
    import threading

    from mathkit import nap

    before = sys.getrecursionlimit()
    a = threading.Thread(target=nap, args=(0.3,))
    b = threading.Thread(target=nap, args=(0.6,))
    a.start()
    import time

    time.sleep(0.1)
    b.start()
    a.join()
    b.join()
    assert sys.getrecursionlimit() == before

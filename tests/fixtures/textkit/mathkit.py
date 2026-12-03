"""A unit whose functions call themselves and each other: `record --from-tests` must only see
the tests' own calls, and must not change what the tests see."""


def depth(n: int) -> int:
    return 0 if n <= 0 else 1 + depth(n - 1)


def fib(n: int) -> int:
    return n if n < 2 else fib(n - 1) + fib(n - 2)


def ident(s: str) -> str:
    return s


def nap(seconds: float) -> float:
    import time

    time.sleep(seconds)
    return seconds

"""A unit for bridge's tests: every kind of value the boundary converts."""


def describe(name: str, sep: str = "-", *, times: int | None = None) -> str:
    return name + sep + ("none" if times is None else str(times))


def divide(a: int, b: int) -> float:
    return a / b


def push(xs: list[int], x: int) -> None:
    xs.append(x)


def stats(xs: list[float]) -> tuple[float, float]:
    return min(xs), max(xs)


def evens(n: int) -> list[int]:
    return [i for i in range(n) if i % 2 == 0]


def maybe(flag: bool) -> int | None:
    return 1 if flag else None


def anything(x):
    return x * 2


def only_pos(a: int, b: int = 2, /) -> int:
    return a - b


def callback(fn, x: int) -> int:
    return fn(x)


def push_then_fail(xs: list[int]) -> None:
    xs.append(1)
    raise ValueError("after")


def twice(xs: list[int], ys: list[int]) -> None:
    xs.append(1)
    ys.append(2)


def main(x: int) -> int:
    return x + 1


def quoted(s: str) -> str:
    '''Return "x"'''
    return "x"


def lookup(table, key):
    return table[key]

"""One portable function, one generator, one that reaches a class hierarchy."""

from shapes import total_area


def evens(n: int):
    for i in range(0, n, 2):
        yield i


def clamp(x: int, low: int, high: int) -> int:
    return max(low, min(x, high))


def area_of(sides: list[float]) -> float:
    return total_area(sides)

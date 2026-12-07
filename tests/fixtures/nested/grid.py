"""Nested lists through the bridge (tests/test_bridge.py)."""


def transpose(g: list[list[int]]) -> list[list[int]]:
    return [list(r) for r in zip(*g)] if g else []


def total(g: list[list[float]]) -> float:
    s = 0.0
    for r in g:
        for v in r:
            s += v
    return s


def cube(n: int) -> list[list[list[str]]]:
    return [[[str(i + j + k) for k in range(n)] for j in range(n)] for i in range(n)]


class Grid:
    def __init__(self) -> None:
        self.cells: list[list[int]] = []

    def fill(self, rows: int, cols: int) -> None:
        self.cells = [[r * cols + c for c in range(cols)] for r in range(rows)]

    def width(self) -> int:
        return max((len(r) for r in self.cells), default=0)

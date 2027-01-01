"""A unit with a function that returns an instance, which record cannot hold (#173)."""


class Shape:
    def __init__(self, side: float):
        self.side = side

    def area(self) -> float:
        raise NotImplementedError


class Square(Shape):
    def area(self) -> float:
        return self.side * self.side


def double(x: float) -> float:
    return 2 * x


def square_of(side: float) -> Square:
    return Square(side)


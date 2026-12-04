"""A class hierarchy: Mojo has structs and traits, no inheritance."""


class Shape:
    def area(self) -> float:
        raise NotImplementedError


class Square(Shape):
    def __init__(self, side: float):
        self.side = side

    def area(self) -> float:
        return self.side * self.side


def total_area(sides: list[float]) -> float:
    return sum([Square(s).area() for s in sides])

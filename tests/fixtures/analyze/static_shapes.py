"""A base that only shares an interface: its subclasses are used through their own types alone
(docs/hierarchies.md, part 3)."""


class Shape:
    sides = 0

    def __init__(self, name: str):
        self.name = name

    def area(self) -> float:
        raise NotImplementedError

    def describe(self) -> str:
        return self.name + ": " + str(self.area())


class Circle(Shape):
    def __init__(self, r: float):
        super().__init__("circle")
        self.r = r

    def area(self) -> float:
        return 3.0 * self.r * self.r


class Square(Shape):
    sides = 4

    def __init__(self, side: float):
        super().__init__("square")
        self.side = side

    def area(self) -> float:
        return self.side * self.side

    def describe(self) -> str:
        return "a " + super().describe()


def circle_area(c: Circle) -> float:
    return c.area()


def square_of(side: float) -> Square:
    return Square(side)

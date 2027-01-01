"""A function that raises for some calls and returns an instance for the others (#173)."""


class Box:
    def __init__(self, x: float):
        self.x = x


def double(x: float) -> float:
    return 2 * x


def checked_square(x: float):
    if x < 0:
        raise ValueError("negative side")
    return Box(x)

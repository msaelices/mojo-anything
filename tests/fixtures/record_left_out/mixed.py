"""A function record can hold for some calls and not for others (#173): the unit still fails."""


class Box:
    def __init__(self, x: float):
        self.x = x


def box_or_value(x: float):
    return Box(x) if x > 0 else x

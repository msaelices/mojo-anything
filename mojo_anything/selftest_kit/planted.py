"""The unit selftest ports wrongly on purpose: values, output, an exception, a list changed in
place and bytes.

It imports `planted_fast` only when PLANTED_FAST is set: selftest's `new-import` row sets it, so
the original imports a module its recording never saw. With PLANTED_TZ set, `shout` ends with the
time zone's name instead of "!": selftest's `other-time-zone` row runs it in another time zone,
where the original gives other results than recorded.
"""

import os

if os.environ.get("PLANTED_FAST"):
    import planted_fast  # noqa: F401

_END = "!"
if os.environ.get("PLANTED_TZ"):
    import time

    _END = time.tzname[0]


def add(a: int, b: int) -> int:
    total = a + b
    if not -(2**63) <= total < 2**63:  # the callers store it in 64 bits
        raise OverflowError("the sum does not fit in 64 bits")
    return total


def greet(name: str) -> None:
    print(f"hello {name}")


def scale(xs: list[float], k: float) -> None:
    for i in range(len(xs)):
        xs[i] *= k


def safe_div(a: float, b: float) -> float:
    if b == 0:
        raise ValueError("b is zero")
    return a / b


def shout(s: str) -> str:
    return s.upper() + _END


def mask(data: bytes) -> bytes:
    return bytes(b ^ 0x5A for b in data)


def invert(buf: bytearray) -> None:
    for i in range(len(buf)):
        buf[i] = 255 - buf[i]


class Words:
    """Words joined by spaces: a field changed in place, a method returning self, equality."""

    def __init__(self, first: str = ""):
        self.text: str = first

    def add(self, word: str) -> "Words":
        self.text = self.text + " " + word if self.text else word
        return self

    def loud(self) -> str:
        return self.text.upper()

    def __eq__(self, other: "Words") -> bool:
        return self.text == other.text


class Shape:
    """A closed hierarchy (docs/hierarchies.md): each call runs the method of its own class."""

    def __init__(self, name: str):
        self.name = name

    def label(self) -> str:
        return "shape " + self.name

    def grown(self) -> "Shape":
        return Shape(self.name + "+")

    def kind(self) -> str:
        raise NotImplementedError("kind")


class Square(Shape):
    def label(self) -> str:
        return "square " + self.name

    def grown(self) -> "Shape":
        return Square(self.name + "+")

    def kind(self) -> str:
        return "square"

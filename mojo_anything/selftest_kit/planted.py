"""The unit selftest ports wrongly on purpose: values, output, an exception and a list changed in
place.

It imports `planted_fast` only when PLANTED_FAST is set: selftest's `new-import` row sets it, so
the original imports a module its recording never saw.
"""

import os

if os.environ.get("PLANTED_FAST"):
    import planted_fast  # noqa: F401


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
    return s.upper() + "!"

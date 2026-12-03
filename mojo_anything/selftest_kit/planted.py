"""The unit selftest ports wrongly on purpose: values, output, an exception and a list changed in
place."""


def add(a: int, b: int) -> int:
    return a + b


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

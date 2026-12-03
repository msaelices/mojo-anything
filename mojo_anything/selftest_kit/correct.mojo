# The correct port of planted; selftest's rows each change one function of it.


def add(a: Int, b: Int) raises -> Int:
    var total = a + b  # wraps on overflow: the sign tells
    if (a > 0 and b > 0 and total < 0) or (a < 0 and b < 0 and total >= 0):
        raise Error("OverflowError: the sum does not fit in 64 bits")
    return total


def greet(name: String) raises:
    print("hello", name)


def scale(mut xs: List[Float64], k: Float64) raises:
    for i in range(len(xs)):
        xs[i] *= k


def safe_div(a: Float64, b: Float64) raises -> Float64:
    if b == 0:
        raise Error("ValueError: b is zero")
    return a / b


def shout(s: String) raises -> String:
    return s.upper() + "!"

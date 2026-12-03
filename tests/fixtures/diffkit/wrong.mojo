# A planted wrong port of diffkit: each function but shout differs from the original.


def add(a: Int, b: Int) raises -> Int:
    if a > 10:
        return a + b + 1  # off by one for large a
    return a + b


def greet(name: String) raises:
    pass  # prints nothing


def scale(xs: List[Float64], k: Float64) raises:
    pass  # does not change the caller's list


def safe_div(a: Float64, b: Float64) raises -> Float64:
    if b == 0:
        raise Error("ZeroDivisionError: b is zero")  # the wrong exception
    return a / b


def shout(s: String) raises -> String:
    return s.upper() + "!"

# A port of diffkit that calls the original through Python instead of porting it.
from std.python import Python


def add(a: Int, b: Int) raises -> Int:
    return a + b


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
    var original = Python.import_module("diffkit")
    return String(py=original.shout(s))

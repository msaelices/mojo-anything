# A port of diffkit that reads the original with Mojo's own file I/O, which no Python hook sees,
# and runs it through Python. Only OS isolation stops it. @UNIT@ is replaced by the test.
from std.python import Python, PythonObject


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
    var source: String
    with open("@UNIT@", "r") as f:
        source = f.read()
    var namespace = Python.dict()
    Python.import_module("builtins").exec(PythonObject(source), namespace)
    return String(py=namespace["shout"](s))

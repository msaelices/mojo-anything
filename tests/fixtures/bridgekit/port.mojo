# A correct port of bridgekit, for bridge's tests.
from std.python import Python, PythonObject


def describe(name: String, sep: String, times: Optional[Int]) raises -> String:
    if times:
        return name + sep + String(times.value())
    return name + sep + "none"


def divide(a: Int, b: Int) raises -> Float64:
    if b == 0:
        raise Error("ZeroDivisionError: division by zero")
    return Float64(a) / Float64(b)


def push(mut xs: List[Int], x: Int) raises:
    xs.append(x)


def stats(xs: List[Float64]) raises -> Tuple[Float64, Float64]:
    if len(xs) == 0:
        raise Error("ValueError: min() iterable argument is empty")
    var lo = xs[0]
    var hi = xs[0]
    for x in xs:
        if x < lo:
            lo = x
        if x > hi:
            hi = x
    return (lo, hi)


def evens(n: Int) raises -> List[Int]:
    var out = List[Int]()
    for i in range(n):
        if i % 2 == 0:
            out.append(i)
    return out^


def maybe(flag: Bool) raises -> Optional[Int]:
    if flag:
        return 1
    return None


def anything(x: PythonObject) raises -> PythonObject:
    return x * 2


def only_pos(a: Int, b: Int) raises -> Int:
    return a - b


def push_then_fail(mut xs: List[Int]) raises:
    xs.append(1)
    raise Error("ValueError: after")


def twice(mut xs: List[Int], mut ys: List[Int]) raises:
    xs.append(1)
    ys.append(2)


def main_(
    x: Int,
) raises -> Int:  # `main` is reserved in Mojo: bridge renames it
    return x + 1


def quoted(
    s: String,  # a signature over several lines, with comments: "def fake(" inside a string
) raises -> String:
    return "x"


def lookup(table: PythonObject, key: PythonObject) raises -> PythonObject:
    # Through python_call, a KeyError or TypeError reaches the caller as itself.
    var rt = Python.import_module("mojo_anything.bridge_runtime")
    var operator = Python.import_module("operator")
    return rt.python_call(operator.getitem, table, key)

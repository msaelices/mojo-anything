# Smallest Python extension module built from Mojo: proves the toolchain can
# build a shared library that Python imports (the bridge every port relies on).
from std.os import abort
from std.python import PythonObject
from std.python.bindings import PythonModuleBuilder


@export
def PyInit_hello_ext() abi("C") -> PythonObject:
    try:
        var m = PythonModuleBuilder("hello_ext")
        m.def_function[add]("add")
        return m.finalize()
    except e:
        abort(String("failed to create module: ", e))


def add(a: PythonObject, b: PythonObject) raises -> PythonObject:
    return PythonObject(Int(py=a) + Int(py=b))

# The two bindings docs/hierarchies.md builds on (#85): a `union` bound to Python as one type,
# its methods dispatching by case, and an arena of union nodes behind a bound type, the nodes'
# fields being indices into it.
from std.os import abort
from std.python import PythonObject
from std.python.bindings import PythonModuleBuilder


@fieldwise_init
struct Circle(Copyable, Movable, Writable):
    var r: Float64


@fieldwise_init
struct Square(Copyable, Movable, Writable):
    var a: Float64


union Shape(Copyable, Movable, Writable):
    case Circle(Circle)
    case Square(Square)

    def area(self) -> Float64:
        match self:
            case .Circle(p):
                return 3.0 * p.r * p.r
            case .Square(p):
                return p.a * p.a


@fieldwise_init
struct Lit(Copyable, Movable, Writable):
    var v: Int


@fieldwise_init
struct Add(Copyable, Movable, Writable):
    var l: Int  # an index into the arena
    var r: Int


union Expr(Copyable, Movable, Writable):
    case Lit(Lit)
    case Add(Add)


struct Arena(Movable, Writable):
    var nodes: List[Expr]

    def __init__(out self):
        self.nodes = List[Expr]()

    def add(mut self, var node: Expr) -> Int:
        self.nodes.append(node^)
        return len(self.nodes) - 1

    def eval(self, i: Int) -> Int:
        match self.nodes[i]:
            case .Lit(p):
                return p.v
            case .Add(p):
                return self.eval(p.l) + self.eval(p.r)


def _circle(r: PythonObject) raises -> PythonObject:
    return PythonObject(alloc=Shape.Circle(Circle(Float64(py=r))))


def _square(a: PythonObject) raises -> PythonObject:
    return PythonObject(alloc=Shape.Square(Square(Float64(py=a))))


def _area(py_self: PythonObject) raises -> PythonObject:
    return PythonObject(py_self.downcast_value_ptr[Shape]()[].area())


def _arena() raises -> PythonObject:
    return PythonObject(alloc=Arena())


def _lit(py_self: PythonObject, v: PythonObject) raises -> PythonObject:
    return PythonObject(
        py_self.downcast_value_ptr[Arena]()[].add(Expr.Lit(Lit(Int(py=v))))
    )


def _add(
    py_self: PythonObject, l: PythonObject, r: PythonObject
) raises -> PythonObject:
    var a = py_self.downcast_value_ptr[Arena]()
    return PythonObject(a[].add(Expr.Add(Add(Int(py=l), Int(py=r)))))


def _eval(py_self: PythonObject, i: PythonObject) raises -> PythonObject:
    return PythonObject(py_self.downcast_value_ptr[Arena]()[].eval(Int(py=i)))


@export
def PyInit_union_ext() abi("C") -> PythonObject:
    try:
        var m = PythonModuleBuilder("union_ext")
        # Qualified type names: a bare one makes Python warn that the type has no `__module__`
        # (a DeprecationWarning, an error under -W error, raised inside the module's init).
        _ = m.add_type[Shape]("union_ext.Shape").def_method[_area]("area")
        _ = (
            m.add_type[Arena]("union_ext.Arena")
            .def_method[_lit]("lit")
            .def_method[_add]("add")
            .def_method[_eval]("eval")
        )
        m.def_function[_circle]("circle")
        m.def_function[_square]("square")
        m.def_function[_arena]("arena")
        return m.finalize()
    except e:
        abort(String("failed to create module: ", e))

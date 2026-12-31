from std.testing import assert_true, TestSuite
from port import Arena, Expr, Lit


def test_one_builds_a_true_lit() raises:
    var arena = Arena()
    var lit = Lit(arena, False)
    var me = arena.add(Expr.Lit(lit.copy()))
    var got = lit.one(me, arena)
    var v = False
    if case .Lit(ref l) = arena[got]:
        v = l.v
    assert_true(v)


def main() raises:
    TestSuite.discover_tests[__functions_in_module()]().run()

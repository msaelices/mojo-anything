"""What docs/hierarchies.md (#85) builds on, checked against the compiler: a `union` is bound to
Python as one type whose methods dispatch by case, and an arena of union nodes lives behind a
bound type. The language side (methods, traps) is in the capability matrix."""

import importlib.util
import subprocess
from pathlib import Path

FIXTURE = Path(__file__).parent / "fixtures" / "union_ext" / "union_ext.mojo"


def _load(tmp_path):
    so = tmp_path / "union_ext.so"
    subprocess.run(["mojo", "build", str(FIXTURE), "--emit", "shared-lib", "-o", str(so)], check=True, stdin=subprocess.DEVNULL, timeout=600)
    spec = importlib.util.spec_from_file_location("union_ext", so)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_union_is_one_python_type_and_an_arena_lives_behind_one(tmp_path):
    mod = _load(tmp_path)
    c, s = mod.circle(1.0), mod.square(2.0)
    assert type(c) is type(s) and type(c).__name__ == "Shape"
    assert type(c).__module__ == "union_ext"  # named with its module (a bare name has none)
    assert (c.area(), s.area()) == (3.0, 4.0)
    arena = mod.arena()
    two, three = arena.lit(2), arena.lit(3)
    five = arena.add(two, three)
    shared = arena.add(five, five)  # one node held twice: a DAG
    assert (five, shared) == (2, 3)
    assert arena.eval(shared) == 10

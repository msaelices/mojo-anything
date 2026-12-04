"""analyze: the blocking feasibility verdict (DECISIONS.md F1 to F4)."""

from __future__ import annotations

import copy
import json
import textwrap
from pathlib import Path

import pytest

from mojo_anything import analyze, bridge, capabilities

FIXTURES = Path(__file__).parent / "fixtures" / "analyze"
MATRIX = capabilities.load("1.2.0")


def _run(name: str, functions=None, matrix=MATRIX) -> dict:
    return analyze.analyze_unit(str(FIXTURES / name), functions, matrix=matrix)


def _found(report: dict, kind: str) -> list[tuple[str, int, str]]:
    return [(f["path"], f["line"], f["what"]) for f in report["findings"] if f["kind"] == kind]


def test_a_class_hierarchy_is_refused_at_the_class_that_inherits():
    report = _run("shapes.py")
    assert report["verdict"] == analyze.BLOCKED
    assert ("shapes.py", 9, "inheritance (class Square(Shape))") in _found(report, "blocks")


def test_a_generator_is_refused_at_its_def():
    report = _run("counting.py")
    assert report["verdict"] == analyze.BLOCKED
    assert _found(report, "blocks") == [("counting.py", 4, "record")]
    assert "is a generator" in report["findings"][0]["why"]


def test_re_needs_a_call_into_python_while_no_regex_package_imports():
    report = _run("words.py")
    assert report["verdict"] == analyze.PYTHON
    (finding,) = [f for f in report["findings"] if f["what"] == "re"]
    assert finding["kind"] == "python" and "mojo-regex lags" in finding["why"] and finding["line"] == 7


def test_re_is_portable_once_a_regex_package_imports():
    matrix = copy.deepcopy(MATRIX)
    for entry in matrix["packages"]["entries"]:
        if entry["name"] == "mojo-regex":
            entry["status"] = "imports"
    report = _run("words.py", matrix=matrix)
    assert report["verdict"] == analyze.PORTABLE
    assert ("words.py", 7, "re") in _found(report, "package")


@pytest.mark.parametrize(("name", "says"), [
    ("checksum.js", "a JavaScript unit: Mojo has no verified bridge to JavaScript"),
    ("checksum.c", "a C unit: its feasibility check is not written yet (issue #20)"),
])
def test_a_unit_in_another_language_is_refused_with_why(name, says):
    report = _run(name)
    assert report["verdict"] == analyze.BLOCKED and says in report["findings"][0]["why"]


def test_a_file_that_does_not_parse_is_refused_at_the_error():
    report = _run("broken.py")
    assert report["verdict"] == analyze.BLOCKED and _found(report, "blocks") == [("broken.py", 5, "syntax")]


def test_unportable_functions_are_left_out_unless_asked_for():
    report = _run("mixed.py")
    assert report["verdict"] == analyze.PORTABLE and report["ported"] == ["clamp"]
    assert "generator" in report["left_out"]["evens"]
    # Through the imported function into the other module's hierarchy.
    assert report["left_out"]["area_of"].startswith("shapes.py:9: inheritance") and "through shapes.total_area" in report["left_out"]["area_of"]
    assert _run("mixed.py", ["clamp"])["verdict"] == analyze.PORTABLE
    asked = _run("mixed.py", ["clamp", "evens"])
    assert asked["verdict"] == analyze.BLOCKED and asked["left_out"] == {}


def test_project_code_a_function_reaches_is_judged_too():
    report = _run("uses_helper.py")
    assert ("helper.py", 2, "generator-expressions") in _found(report, "risk")
    assert any("through helper.add_all" in f["why"] for f in report["findings"])


def _judge(tmp_path: Path, code: str, params=(), returns="Int") -> dict:
    """A unit judged without its worker: the description bridge would give is made up."""
    unit = tmp_path / "unit.py"
    unit.write_text(textwrap.dedent(code))
    described = {"functions": {"f": {"params": [{"name": n, "mojo": t} for n, t in params], "returns": returns}}, "skipped": {}}
    return analyze.analyze_unit(str(unit), None, matrix=MATRIX, described=described)


def test_constructs_are_found_and_weighed_by_the_matrix(tmp_path):
    report = _judge(tmp_path, '''
        import json

        def f(xs, s):
            global COUNT
            g = lambda x: x
            del xs[0]
            t = f"{s:>8}"
            n = sum(x for x in xs)
            for x in xs:
                pass
            else:
                pass
            assert n
            return s[1:] + json.dumps(xs) + str(len(s)) + s.upper()
        ''', params=[("xs", "PythonObject"), ("s", "String")])
    found = {(f["kind"], f["what"].split(" (")[0]) for f in report["findings"]}
    assert {("blocks", "global-variables"), ("risk", "lambda"), ("risk", "del"), ("risk", "f-strings"), ("risk", "format-spec"),
            ("risk", "generator-expressions"), ("risk", "for-else"), ("risk", "assert"), ("risk", "slices"), ("risk", "str-index"),
            ("risk", "str-len"), ("risk", "str-case"), ("python", "json"), ("risk", "untyped xs")} <= found, found
    assert report["verdict"] == analyze.BLOCKED


def test_custom_exceptions_and_enums_are_traps_not_hierarchies(tmp_path):
    report = _judge(tmp_path, '''
        from enum import Enum

        class Bad(ValueError):
            pass

        class Worse(Bad):
            pass

        class Color(Enum):
            RED = 1

        def f(x):
            if x == Color.RED:
                raise Worse("no")
            raise Bad("no")
        ''')
    found = {f["what"].split(" (")[0] for f in report["findings"]}
    assert "custom-exceptions" in found and "enums" in found and "inheritance" not in found, report["findings"]


def test_hinted_types_without_a_mojo_form_cross_as_python(tmp_path):
    report = _judge(tmp_path, '''
        from fractions import Fraction

        def f(x: Fraction) -> Fraction:
            return x
        ''', params=[("x", "PythonObject")], returns="PythonObject")
    assert {"parameter x", "return"} <= {w for _, _, w in _found(report, "python")}
    assert report["verdict"] == analyze.PYTHON


def test_third_party_packages_are_calls_into_python(tmp_path):
    report = _judge(tmp_path, '''
        import numpy as np

        def f(x):
            return np.sum(x)
        ''')
    assert ("unit.py", 5, "numpy") in _found(report, "python")


def test_units_are_ranked_best_first():
    reports = analyze.rank([_run(n) for n in ("shapes.py", "words.py", "mixed.py")])
    assert [Path(r["unit"]).name for r in reports] == ["mixed.py", "words.py", "shapes.py"]


def test_a_mojo_without_a_matrix_is_judged_with_the_newest_older_one():
    matrix, note = analyze.load_matrix("1.3.0.dev2026120205")
    assert matrix["mojo"] == "1.2" and "judged with Mojo 1.2's" in note
    with pytest.raises(analyze.AnalyzeFailed):
        analyze.load_matrix("0.9.0")


def test_an_unsupported_construct_must_say_what_a_port_does_instead():
    matrix = copy.deepcopy(MATRIX)
    entry = next(e for e in matrix["language"] if e["id"] == "generators")
    del entry["fallback"]
    assert any("generators" in p and "fallback" in p for p in capabilities.schema_problems(matrix))


def test_cli_exit_code_and_json(capsys):
    assert analyze.main([str(FIXTURES / "mixed.py"), "--version", "1.2.0"]) == 0
    out = capsys.readouterr().out
    assert "mixed.py: portable: 1 function (clamp)" in out and "left out evens" in out
    assert analyze.main([str(FIXTURES / "shapes.py"), str(FIXTURES / "words.py"), "--version", "1.2.0", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert [u["verdict"] for u in data["units"]] == [analyze.PYTHON, analyze.BLOCKED]
    assert analyze.main([str(FIXTURES / "shapes.py"), str(FIXTURES / "words.py"), "--fn", "words"]) == 2
    assert "--fn names functions of one unit" in capsys.readouterr().err


def test_bridge_refuses_what_analyze_judges_not_portable(tmp_path):
    with pytest.raises(bridge.BridgeFailed, match="not portable today(.|\n)*shapes.py:9"):
        bridge.new(str(FIXTURES / "shapes.py"), tmp_path / "port")
    result = bridge.new(str(FIXTURES / "mixed.py"), tmp_path / "mixed")
    assert result["functions"] == ["clamp"] and result["skipped"]["area_of"].startswith("analyze: shapes.py:9")
    assert result["verdict"] == analyze.PORTABLE

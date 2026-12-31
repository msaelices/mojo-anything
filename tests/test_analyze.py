"""analyze: the blocking feasibility verdict (DECISIONS.md F1 to F4)."""

from __future__ import annotations

import ast
import copy
import json
import textwrap
from pathlib import Path

import pytest

from mojo_anything import analyze, bridge, capabilities, graphs
from mojo_anything import classes as classes_mod

FIXTURES = Path(__file__).parent / "fixtures" / "analyze"
MATRIX = capabilities.load("1.3.0")


def _run(name: str, functions=None, matrix=MATRIX) -> dict:
    return analyze.analyze_unit(str(FIXTURES / name), functions, matrix=matrix)


def _found(report: dict, kind: str) -> list[tuple[str, int, str]]:
    return [(f["path"], f["line"], f["what"]) for f in report["findings"] if f["kind"] == kind]


def test_a_function_that_uses_a_class_hierarchy_is_left_out_at_the_class_that_inherits():
    """The hierarchy itself is ported (docs/hierarchies.md); a function using its instances is not
    yet, unlike one using a class on its own."""
    report = _run("shapes.py")
    assert report["verdict"] == analyze.PORTABLE and report["ported_classes"] == ["Shape", "Square"]
    assert report["left_out"]["total_area"].startswith("shapes.py:9: hierarchy instances (class Square(Shape)): a function that builds"), report["left_out"]


def test_a_generator_is_refused_at_its_def():
    report = _run("counting.py")
    assert report["verdict"] == analyze.BLOCKED
    assert _found(report, "blocks") == [("counting.py", 4, "record")]
    assert "is a generator" in report["findings"][0]["why"]


def _no_sources():
    matrix = copy.deepcopy(MATRIX)
    matrix.pop("sources", None)
    return matrix


def test_re_needs_a_call_into_python_while_no_regex_package_imports_or_builds():
    report = _run("words.py", matrix=_no_sources())
    assert report["verdict"] == analyze.PYTHON
    (finding,) = [f for f in report["findings"] if f["what"] == "re"]
    assert finding["kind"] == "python" and "mojo-regex lags" in finding["why"] and finding["line"] == 7


def test_a_lagging_package_that_builds_from_source_is_proposed_for_the_users_yes():
    report = _run("words.py")
    assert report["verdict"] == analyze.PORTABLE
    (finding,) = [f for f in report["findings"] if f["what"] == "re"]
    assert finding["kind"] == "package" and finding["line"] == 7
    assert "mojo-regex lags on the channel but builds from its source (https://github.com/msaelices/mojo-regex at 9360d58c4d69, MIT, checked " in finding["why"]
    assert "Its own code, not Python's" in finding["why"]
    assert "with the user's yes, `capabilities source mojo-regex --yes`, then the port imports `regex`" in finding["why"]


def test_a_compiler_judged_with_an_older_matrix_is_not_offered_its_source_builds():
    matrix, note = analyze.load_matrix("1.4.0.dev2027010105")
    assert note and "sources" not in matrix  # `capabilities source` would refuse this compiler
    (finding,) = [f for f in _run("words.py", matrix=matrix)["findings"] if f["what"] == "re"]
    assert finding["kind"] == "python"


def test_the_header_says_how_old_the_package_snapshot_is(capsys):
    assert analyze.main([str(FIXTURES / "words.py")]) == 0
    header = capsys.readouterr().out.splitlines()[0]
    assert f"package snapshot of {MATRIX['packages']['fetched']}" in header and "--live-packages" in header, header
    assert analyze.main([str(FIXTURES / "words.py"), "--json"]) == 0
    known = json.loads(capsys.readouterr().out)["packages"]
    assert known["fetched"] == MATRIX["packages"]["fetched"] and known["age_days"] >= 0 and known["live"] == []
    # A unit that names no package has no such note.
    assert analyze.main([str(FIXTURES / "mixed.py")]) == 0
    assert "snapshot" not in capsys.readouterr().out.splitlines()[0]


def test_a_package_checked_now_says_so():
    matrix = _no_sources()
    matrix["packages"]["live"] = ["mojo-regex"]
    (finding,) = [f for f in _run("words.py", matrix=matrix)["findings"] if f["what"] == "re"]
    assert "checked on the channel now" in finding["why"]
    (finding,) = [f for f in _run("words.py", matrix=_no_sources())["findings"] if f["what"] == "re"]
    assert "checked" not in finding["why"] and "snapshot" not in finding["why"]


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
    ("checksum.h", "a C header: the unit is the .c file that defines the functions"),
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
            ("risk", "generator-expressions"), ("risk", "assert"), ("risk", "slices"), ("risk", "str-index"),
            ("risk", "str-len"), ("risk", "str-case"), ("package", "json"), ("risk", "untyped xs")} <= found, found
    assert ("risk", "for-else") not in found  # runs as in Python since Mojo 1.3
    assert report["verdict"] == analyze.BLOCKED


def test_powers_and_find_are_risks_where_the_port_may_differ(tmp_path):
    lines = {"n ** 2": [], "n ** +2": [], "n ** k": ["float-pow", "int-negative-power"], "n ** -1": ["float-pow", "int-negative-power"],
             "n ** 0.5": ["float-pow"], "n ** -0.5": ["float-pow"], "pow(n, k)": ["float-pow", "int-negative-power"], "pow(n, 2)": [],
             "math.pow(n, k)": ["float-pow"], "s.find('a')": ["str-find"], "s.rfind('a')": ["str-find"]}
    ids = {"float-pow", "int-negative-power", "str-find"}
    for expression, expected in lines.items():
        report = _judge(tmp_path, f"import math\n\ndef f(n, k, s):\n    return {expression}\n", params=[("n", "Int"), ("k", "Int"), ("s", "String")])
        found = sorted(f["what"] for f in report["findings"] if f["kind"] == "risk" and f["what"] in ids)
        assert found == expected, (expression, found)
    report = _judge(tmp_path, "def f(n, k):\n    n **= k\n    return n\n", params=[("n", "Int"), ("k", "Int")])
    assert sorted(f["what"] for f in report["findings"] if f["kind"] == "risk" and f["what"] in ids) == ["float-pow", "int-negative-power"]
    report = _judge(tmp_path, "from math import pow\n\ndef f(n, k):\n    return pow(n, k)\n", params=[("n", "Int"), ("k", "Int")])
    assert sorted(f["what"] for f in report["findings"] if f["kind"] == "risk" and f["what"] in ids) == ["float-pow"]  # a float power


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


def test_match_and_the_patterns_mojo_refuses_are_found(tmp_path):
    report = _judge(tmp_path, '''
        def f(x):
            match x:
                case {"a": v}:
                    return v
                case Point(0, y):
                    return y
                case Point(x=0, y=y) | [y, *_]:
                    return y
                case str():
                    return 1
                case 1 | 2:
                    return 0
            return -1
        ''')
    lines = {f["what"]: f["lines"] for f in report["findings"] if f["kind"] == "risk"}
    assert lines["match"] == [3] and lines["match-mapping"] == [4], lines
    assert lines["match-class-pattern"] == [6, 10], lines  # a keyword struct pattern ports as is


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
    reports = analyze.rank([_run(n) for n in ("counting.py", "words.py", "mixed.py")])
    assert [Path(r["unit"]).name for r in reports] == ["mixed.py", "words.py", "counting.py"]


def test_a_mojo_without_a_matrix_is_judged_with_the_newest_older_one():
    matrix, note = analyze.load_matrix("1.4.0.dev2026122505")
    assert matrix["mojo"] == "1.3" and "judged with Mojo 1.3's" in note
    with pytest.raises(analyze.AnalyzeFailed):
        analyze.load_matrix("0.9.0")


def test_an_unsupported_construct_must_say_what_a_port_does_instead():
    matrix = copy.deepcopy(MATRIX)
    entry = next(e for e in matrix["language"] if e["id"] == "generators")
    del entry["fallback"]
    assert any("generators" in p and "fallback" in p for p in capabilities.schema_problems(matrix))


def test_cli_exit_code_and_json(capsys):
    assert analyze.main([str(FIXTURES / "mixed.py"), "--version", "1.3.0"]) == 0
    out = capsys.readouterr().out
    assert "mixed.py: portable: 1 function (clamp)" in out and "left out evens" in out
    assert analyze.main([str(FIXTURES / "counting.py"), str(FIXTURES / "words.py"), "--version", "1.3.0", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert [u["verdict"] for u in data["units"]] == [analyze.PORTABLE, analyze.BLOCKED]  # re: mojo-regex builds from source
    assert analyze.main([str(FIXTURES / "counting.py"), str(FIXTURES / "words.py"), "--fn", "words"]) == 2
    assert "--fn names functions of one unit" in capsys.readouterr().err


def test_bridge_refuses_what_analyze_judges_not_portable(tmp_path):
    # (shapes.py's hierarchy is bridged now, its stubs written before gate checks it: #85.)
    with pytest.raises(bridge.BridgeFailed, match="not portable today(.|\n)*animals.py:6"):
        bridge.new(str(FIXTURES / "star.py"), tmp_path / "port")
    result = bridge.new(str(FIXTURES / "mixed.py"), tmp_path / "mixed")
    assert result["functions"] == ["clamp"] and result["skipped"]["area_of"].startswith("analyze: shapes.py:9")
    assert result["verdict"] == analyze.PORTABLE


def test_a_module_level_value_is_followed_to_what_it_needs():
    report = _run("patterns.py", matrix=_no_sources())  # WORD = re.compile(...): still a regex
    assert report["verdict"] == analyze.PYTHON
    assert any(f["what"] == "re" and "through WORD" in f["why"] for f in report["findings"])


def test_names_from_a_star_import_are_judged():
    report = _run("star.py")
    assert report["verdict"] == analyze.BLOCKED and ("animals.py", 6, "inheritance (class Dog(Animal))") in _found(report, "blocks")


def test_a_parameter_shadows_the_module_it_is_named_after():
    assert _run("shadow.py")["verdict"] == analyze.PORTABLE


def test_a_unit_given_as_a_module_name_keeps_its_package(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(FIXTURES))
    report = analyze.analyze_unit("pkg.rel", None, matrix=MATRIX)  # a relative import inside
    assert report["verdict"] == analyze.PORTABLE and report["ported"] == ["twice"]
    monkeypatch.setenv("PYTHONPATH", str(FIXTURES))
    assert bridge.new("pkg.rel", tmp_path / "port")["functions"] == ["twice"]


def test_the_standard_library_is_judged_by_the_matrix_not_scanned():
    import statistics

    report = analyze.analyze_unit(statistics.__file__, ["mean"], matrix=MATRIX)
    assert report["verdict"] == analyze.PYTHON
    assert {"fractions", "functools"} <= {f["what"] for f in report["findings"] if f["kind"] == "python"}


def test_inheritance_inside_a_function_and_defs_inside_if_blocks(tmp_path):
    report = _judge(tmp_path, '''
        import sys

        if sys.version_info >= (3, 0):
            def f(x):
                class A:
                    pass

                class B(A):
                    pass

                return B()
        ''')
    assert report["verdict"] == analyze.BLOCKED and ("unit.py", 9, "inheritance") in _found(report, "blocks")


def test_a_function_whose_code_cannot_be_read_is_not_portable(tmp_path):
    report = _judge(tmp_path, "f = len\n")
    assert report["verdict"] == analyze.BLOCKED and _found(report, "blocks") == [("unit.py", 0, "source")]


def test_a_file_in_another_encoding_is_read_as_it_declares(tmp_path):
    unit = tmp_path / "unit.py"
    unit.write_bytes("# -*- coding: latin-1 -*-\ndef f(x):\n    return 'é' + x\n".encode("latin-1"))
    described = {"functions": {"f": {"params": [{"name": "x", "mojo": "String"}], "returns": "String"}}, "skipped": {}}
    assert analyze.analyze_unit(str(unit), None, matrix=MATRIX, described=described)["verdict"] == analyze.PORTABLE


def test_a_risk_shared_by_functions_is_listed_once(tmp_path):
    unit = tmp_path / "unit.py"
    unit.write_text("def f(x):\n    return x / 2\n\n\ndef g(x):\n    return x / 3\n")
    described = {"functions": {n: {"params": [{"name": "x", "mojo": "Float64"}], "returns": "Float64"} for n in "fg"}, "skipped": {}}
    report = analyze.analyze_unit(str(unit), None, matrix=MATRIX, described=described)
    (division,) = [f for f in report["findings"] if f["what"] == "int-division"]
    assert division["functions"] == ["f", "g"] and division["lines"] == [2, 6]


def test_sum_and_fsum_are_risks_by_any_name_but_not_a_sum_of_ints(tmp_path):
    unit = tmp_path / "unit.py"
    unit.write_text(textwrap.dedent("""\
        import builtins
        import math
        from math import fsum as exact


        def f(xs, words, n):
            a = sum(xs)
            b = math.fsum(xs)
            c = exact(xs)
            d = builtins.sum(xs)
            e = sum(range(n)) + sum(len(w) for w in words)
            return a + b + c + d + e
        """))
    params = [{"name": p, "mojo": t} for p, t in (("xs", "List[Float64]"), ("words", "List[String]"), ("n", "Int"))]
    described = {"functions": {"f": {"params": params, "returns": "Float64"}}, "skipped": {}}
    report = analyze.analyze_unit(str(unit), None, matrix=MATRIX, described=described)
    (risk,) = [f for f in report["findings"] if f["what"] == "float-sum"]
    assert risk["kind"] == "risk" and risk["lines"] == [7, 8, 9, 10] and "Neumaier" in risk["why"]


def test_every_report_has_the_same_keys():
    keys = {frozenset(_run(n)) for n in ("broken.py", "checksum.js", "words.py", "counting.py")}
    assert len(keys) == 1


def test_one_target_that_cannot_be_judged_keeps_the_others(capsys):
    assert analyze.main([str(FIXTURES / "words.py"), str(FIXTURES / "missing.py"), "--version", "1.3.0"]) == 2
    captured = capsys.readouterr()
    assert "words.py: portable: " in captured.out and "missing.py" in captured.err


def test_a_module_level_value_of_a_sibling_module_is_followed():
    report = _run("from_patterns.py", matrix=_no_sources())
    assert report["verdict"] == analyze.PYTHON
    (regex,) = [f for f in report["findings"] if f["what"] == "re"]
    assert regex["functions"] == ["count", "first"] and regex["path"] == "patterns.py"


def test_every_definition_of_a_name_is_judged(tmp_path):
    report = _judge(tmp_path, '''
        import sys

        class A:
            pass

        class B(A):
            pass

        if sys.version_info < (3, 0):
            def f(x):
                return x
        else:
            def f(x):
                return B()
        ''')
    assert "f" in report["left_out"] and "hierarchy instances" in report["left_out"]["f"], report["left_out"]


def test_an_installed_package_is_scanned_though_it_lives_under_the_stdlib_folder(tmp_path, monkeypatch):
    site = tmp_path / "lib" / "site-packages" / "vpkg"
    site.mkdir(parents=True)
    (site / "__init__.py").write_text("")
    (site / "shapes.py").write_text("class A:\n    pass\n\n\nclass B(A):\n    pass\n")
    (site / "unit.py").write_text("from .shapes import B\n\n\ndef f(x):\n    return B()\n")
    monkeypatch.setattr(analyze, "STDLIB_DIRS", {(tmp_path / "lib").resolve()})
    monkeypatch.setattr(analyze, "PACKAGE_DIRS", {(tmp_path / "lib" / "site-packages").resolve()})
    described = {"functions": {"f": {"params": [{"name": "x", "mojo": "PythonObject"}], "returns": "PythonObject"}}, "skipped": {}}
    report = analyze.analyze_unit(str(site / "unit.py"), None, matrix=MATRIX, described=described)
    assert report["verdict"] == analyze.BLOCKED and ("shapes.py", 5, "inheritance (class B(A))") in _found(report, "blocks")


def test_targets_that_could_not_be_judged_are_in_the_json(capsys):
    assert analyze.main([str(FIXTURES / "words.py"), str(FIXTURES / "missing.py"), "--version", "1.3.0", "--json"]) == 2
    data = json.loads(capsys.readouterr().out)
    assert len(data["units"]) == 1 and "missing.py" in data["failed"][0]


def test_a_function_doing_little_work_per_call_is_flagged_for_speed():
    report = analyze.analyze_unit(str(FIXTURES / "mixed.py"), ["clamp"], matrix=MATRIX, speed=True)
    (finding,) = [f for f in report["findings"] if f["kind"] == "speed"]
    assert finding["what"] == "little work per call" and finding["functions"] == ["clamp"] and finding["line"] == 11
    assert "ported alone it is unlikely to be much faster" in finding["why"]
    assert report["verdict"] == analyze.PORTABLE  # advice, not a blocker


def test_a_function_doing_real_work_per_call_is_not_flagged():
    report = analyze.analyze_unit(str(FIXTURES / "heavy.py"), None, matrix=MATRIX, speed=True)
    assert not [f for f in report["findings"] if f["kind"] == "speed"], report["findings"]


def test_speed_is_only_estimated_when_asked(capsys):
    assert not [f for f in _run("mixed.py")["findings"] if f["kind"] == "speed"]  # bridge's call
    assert analyze.main([str(FIXTURES / "mixed.py"), "--version", "1.3.0"]) == 0
    assert "speed" not in capsys.readouterr().out


def test_a_call_that_never_ends_costs_only_its_own_function(capfd, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert analyze.main([str(FIXTURES / "speedy.py"), "--version", "1.3.0", "--speed", "--json", "--fn", "count_to",
                         "--fn", "tiny", "--fn", "noisy", "--fn", "touch"]) == 0
    captured = capfd.readouterr()  # file descriptors: the worker's raw writes would show here
    data = json.loads(captured.out)  # the functions' own output reached neither stdout nor stderr
    assert "noise" not in captured.out + captured.err
    speed = {(", ".join(f["functions"]), f["what"]) for f in data["units"][0]["findings"] if f["kind"] == "speed"}
    assert ("tiny", "little work per call") in speed  # timed, though count_to hangs
    assert not any("count_to" in names for names, _ in speed)  # ran past the limit: work enough
    assert not list(tmp_path.iterdir())  # touch wrote in a scratch folder, not here


def test_a_function_another_ported_one_calls_is_not_flagged():
    report = analyze.analyze_unit(str(FIXTURES / "speedy.py"), ["tiny", "helper"], matrix=MATRIX, speed=True)
    flagged = {n for f in report["findings"] if f["kind"] == "speed" for n in f["functions"]}
    assert "tiny" in flagged and "helper" not in flagged


def test_speed_times_the_calls_given(tmp_path):
    inputs = tmp_path / "inputs.jsonl"
    inputs.write_text('{"fn": "checksum", "args": ["abc"], "kwargs": {}}\n')
    report = analyze.analyze_unit(str(FIXTURES / "heavy.py"), None, matrix=MATRIX, speed=True, inputs=analyze.read_inputs(inputs))
    assert not [f for f in report["findings"] if f["kind"] == "speed"]
    assert analyze.main([str(FIXTURES / "heavy.py"), "--inputs", str(inputs)]) == 2  # --inputs needs --speed


def test_mutually_recursive_functions_are_both_judged():
    report = analyze.analyze_unit(str(FIXTURES / "speedy.py"), ["is_even", "is_odd"], matrix=MATRIX, speed=True)
    flagged = {n for f in report["findings"] if f["kind"] == "speed" for n in f["functions"]}
    assert flagged == {"is_even", "is_odd"}, report["findings"]


def test_real_calls_with_plenty_of_work_are_enough_not_not_timed(tmp_path):
    inputs = tmp_path / "inputs.jsonl"
    inputs.write_text("".join(f'{{"fn": "crunch", "args": [{300000 + i}], "kwargs": {{}}}}\n' for i in range(400)))
    report = analyze.analyze_unit(str(FIXTURES / "speedy.py"), ["crunch"], matrix=MATRIX, speed=True, inputs=analyze.read_inputs(inputs))
    assert not [f for f in report["findings"] if f["kind"] == "speed"], report["findings"]


def test_inputs_are_checked(tmp_path, capsys):
    inputs = tmp_path / "inputs.jsonl"
    inputs.write_text('{"fn": "nosuch", "args": [1], "kwargs": {}}\n')
    assert analyze.main([str(FIXTURES / "speedy.py"), "--speed", "--inputs", str(inputs)]) == 2
    assert "does not define: nosuch" in capsys.readouterr().err
    assert analyze.main([str(FIXTURES / "speedy.py"), str(FIXTURES / "heavy.py"), "--speed", "--inputs", str(inputs)]) == 2
    inputs.write_text('{"fn": "tiny", "args": [{"$weird": 1}, 2], "kwargs": {}}\n')
    assert analyze.main([str(FIXTURES / "speedy.py"), "--speed", "--inputs", str(inputs)]) == 2
    assert "inputs.jsonl:1" in capsys.readouterr().err


def test_copying_large_arguments_does_not_count_as_work(tmp_path):
    """sum over 200000 floats takes ~1.5 ms; their crossing would cost ~40 ms: flagged."""
    inputs = tmp_path / "inputs.jsonl"
    from mojo_anything.cases import encode_value

    line = json.dumps({"fn": "total", "args": [encode_value([0.5] * 200_000)], "kwargs": {}})
    inputs.write_text((line + "\n") * 8)
    report = analyze.analyze_unit(str(FIXTURES / "speedy.py"), ["total"], matrix=MATRIX, speed=True, inputs=analyze.read_inputs(inputs))
    assert [f["what"] for f in report["findings"] if f["kind"] == "speed"] == ["little work per call"]


def test_private_functions_are_ported_when_named():
    report = _run("private_core.py")
    assert report["verdict"] == analyze.BLOCKED and "name them with --fn" in report["findings"][0]["why"]
    named = _run("private_core.py", ["_crc8"])
    assert named["ported"] == ["_crc8"] and named["verdict"] != analyze.BLOCKED


def test_an_optional_accelerator_that_is_not_installed_is_a_risk_not_a_call():
    report = _run("accelerated.py")
    assert report["verdict"] == analyze.PORTABLE
    (finding,) = [f for f in report["findings"] if f["what"] == "_no_such_accelerator"]
    assert finding["kind"] == "risk" and "not installed" in finding["why"]


def test_missing_modules_with_a_rewrite_are_risks():
    report = _run("codes.py")
    assert report["verdict"] == analyze.PORTABLE, report["findings"]
    whats = {f["what"].split(" (")[0]: f["kind"] for f in report["findings"]}
    assert whats.get("collections.defaultdict") == "risk" and whats.get("enums") == "risk" and "enum" not in whats


def test_a_stdlib_rewrite_needs_a_note():
    matrix = copy.deepcopy(MATRIX)
    entry = next(e for e in matrix["stdlib"] if e["python"] == "bisect")
    entry["fallback"] = "rewrite"
    assert any("bisect" in p and "note" in p for p in capabilities.schema_problems(matrix))


def test_bridge_ports_a_private_function_named_with_fn(tmp_path):
    assert bridge.new(str(FIXTURES / "private_core.py"), tmp_path / "port", functions=["_crc8"])["functions"] == ["_crc8"]


def test_an_accelerator_next_to_the_unit_counts_as_installed(tmp_path):
    import importlib.machinery

    (tmp_path / f"_fastdbl{importlib.machinery.EXTENSION_SUFFIXES[0]}").write_bytes(b"")  # found, never loaded
    assert analyze._installed("_fastdbl", tmp_path) and not analyze._installed("_fastdbl", tmp_path / "elsewhere")


def test_an_installed_optional_module_stays_a_call(tmp_path):
    report = _judge(tmp_path, """
        try:
            import pytest
        except ImportError:
            pytest = None

        def f(x):
            return pytest.approx(x) if pytest else x
        """)
    assert ("unit.py", 8, "pytest") in _found(report, "python")


def test_a_third_party_base_named_like_enum_is_a_call(tmp_path):
    report = _judge(tmp_path, """
        import traitlets_like

        class Mode(traitlets_like.Enum):
            A = 1

        def f(x):
            return Mode.A
        """)
    assert any(f[2] == "traitlets_like" for f in _found(report, "python")), report["findings"]


def test_enum_built_at_run_time_has_no_rewrite(tmp_path):
    report = _judge(tmp_path, """
        from enum import Enum

        def f(names):
            return Enum("E", names)
        """)
    assert any(f[2] == "enum" for f in _found(report, "python")), report["findings"]


def test_from_tests_captures_a_named_private_function(tmp_path):
    from mojo_anything import record

    unit = tmp_path / "pc.py"
    unit.write_text("def _crc8(x: int) -> int:\n    return (x * 7) % 256\n\n\ndef crc8(x: int) -> int:\n    return _crc8(x)\n")
    (tmp_path / "test_pc.py").write_text("from pc import _crc8\n\n\ndef test_it():\n    assert _crc8(3) == 21\n")
    out = tmp_path / "rec"
    assert record.main([str(unit), "--out", str(out), "--fn", "_crc8", "--cases", "0", "--from-tests", str(tmp_path / "test_pc.py")]) == 0
    cases = [json.loads(line) for line in (out / "cases.jsonl").read_text().splitlines()]
    assert [(c["fn"], c["src"]) for c in cases] == [("_crc8", "tests")]


def test_bridge_refuses_names_the_shim_needs_and_dunders(tmp_path):
    unit = tmp_path / "dun.py"
    unit.write_text("def _mojo_anything_rt(x: int) -> int:\n    return x\n")
    with pytest.raises(bridge.BridgeFailed, match="the shim uses the name"):
        bridge.new(str(unit), tmp_path / "port", functions=["_mojo_anything_rt"])


def test_from_tests_never_takes_the_units_call_to_itself_for_a_tests(tmp_path):
    from mojo_anything import record

    unit = tmp_path / "pp.py"
    unit.write_text("def inner(x: int) -> int:\n    return x + 1\n\n\ndef outer(x: int) -> int:\n    return inner(x) * 2\n")
    (tmp_path / "test_pp.py").write_text("from pp import outer\n\n\ndef test_it():\n    assert outer(3) == 8\n")
    with pytest.raises(record.RecordFailed, match="nothing to record"):  # no test calls inner itself
        record.record(str(unit), tmp_path / "rec", functions=["inner"], count=0, from_tests=[str(tmp_path / "test_pp.py")])


def test_every_keyword_analyze_checks_is_one_bridge_renames():
    assert analyze.MOJO_KEYWORDS | analyze.MOJO_PARAM_KEYWORDS <= bridge.MOJO_RESERVED


def test_names_that_are_mojo_keywords_are_risks(tmp_path):
    unit = tmp_path / "unit.py"
    unit.write_text(textwrap.dedent("""\
        def lcs(x, case, out=0):
            match = 1 if x else 0
            for ref in x:
                pass
            try:
                return match + case + out
            except ZeroDivisionError as var:
                return re.match(x, x)
        """))
    params = [{"name": "x", "mojo": "String"}, {"name": "case", "mojo": "Int"}, {"name": "out", "mojo": "Int"}]
    described = {"functions": {"lcs": {"params": params, "returns": "Int"}}, "skipped": {}}
    report = analyze.analyze_unit(str(unit), None, matrix=MATRIX, described=described)
    found = sorted((f["line"], f["what"]) for f in report["findings"] if f["what"].startswith("mojo-keywords"))
    assert found == [(1, "mojo-keywords (case)"), (1, "mojo-keywords (out)"), (2, "mojo-keywords (match)"),
                     (3, "mojo-keywords (ref)"), (7, "mojo-keywords (var)")], found  # re.match is not a binding
    assert report["verdict"] == analyze.PORTABLE


def test_a_bytes_says_its_items_are_uint8_and_is_no_int(tmp_path):
    report = _judge(tmp_path, "def f(data: bytes) -> bytes:\n    return data\n", params=[("data", "List[UInt8]")], returns="List[UInt8]")
    risks = sorted(f["what"] for f in report["findings"] if f["kind"] == "risk")
    assert risks == ["bytes-items"] and report["verdict"] == analyze.PORTABLE, risks
    report = _judge(tmp_path, "def f(data: bytes) -> int:\n    return len(data)\n", params=[("data", "List[UInt8]")])
    assert sorted(f["what"] for f in report["findings"] if f["kind"] == "risk") == ["bytes-items", "int-overflow"]


def test_the_keywords_of_mojo_1_3_are_risks_and_renamed(tmp_path):
    unit = tmp_path / "unit.py"
    unit.write_text("def union(guard, enum=0):\n    return guard + enum\n")
    params = [{"name": "guard", "mojo": "Int"}, {"name": "enum", "mojo": "Int"}]
    described = {"functions": {"union": {"params": params, "returns": "Int"}}, "skipped": {}}
    report = analyze.analyze_unit(str(unit), None, matrix=MATRIX, described=described)
    found = sorted(f["what"] for f in report["findings"] if f["what"].startswith("mojo-keywords"))
    assert found == ["mojo-keywords (enum)", "mojo-keywords (guard)", "mojo-keywords (union)"], found
    assert [bridge.mojo_name(n) for n in ("union", "guard", "enum")] == ["union_", "guard_", "enum_"]


# ---------------------------------------------------------------------------------------------
# Classes ported as structs (docs/classes.md)
# ---------------------------------------------------------------------------------------------


def test_plain_classes_are_portable_with_their_fields_and_methods():
    report = analyze.analyze_unit(str(FIXTURES / "stack.py"), None, matrix=MATRIX, described={"functions": {}, "skipped": {}})
    assert report["verdict"] == analyze.PORTABLE and report["ported_classes"] == ["Counter", "Stack"]
    assert report["classes"]["Stack"]["fields"] == ["items"] and report["classes"]["Counter"]["fields"] == ["name", "count"]
    assert "_Private" not in report["classes"]
    assert report["classes"]["Stack"]["kinds"] == {"items": "container"}
    assert report["classes"]["Counter"]["kinds"] == {"name": "scalar", "count": "scalar"}
    assert not [f for f in report["findings"] if f["what"].startswith("class (class")]  # not judged again as a class used


def test_fn_names_a_class():
    report = analyze.analyze_unit(str(FIXTURES / "stack.py"), ["Stack"], matrix=MATRIX)
    assert report["ported_classes"] == ["Stack"] and report["ported"] == []


@pytest.mark.parametrize(("body", "line", "what"), [
    ("def __init__(self, items: list):\n        self.items = items\n", 3, "field items"),
    ("def __init__(self):\n        self.items = []\n\n    def all(self):\n        return self.items\n", 6, "field items"),
    ("def __init__(self):\n        self.items = []\n\n    def save(self):\n        keep(self.items)\n", 6, "field items"),
    ("def __init__(self):\n        self.items = []\n\n    def alias(self):\n        xs = self.items\n        return xs\n", 6, "field items"),
    ("def __init__(self):\n        self.n = 0\n\n    def grow(self):\n        self.extra = 1\n", 6, "attribute extra"),
    ("def __init__(self, x: int):\n        if x:\n            self.cache = x\n", 4, "field cache"),
    ("def __init__(self):\n        self.n = 0\n        self.reset()\n\n    def reset(self):\n        self.n = 0\n", 4, "__init__ calls a method"),
    ("def __init__(self):\n        self.n = 0\n        REGISTRY.append(self)\n", 4, "self escapes __init__"),
    ("@staticmethod\n    def make():\n        return 1\n", 2, "decorated method"),
    ("CACHE = []\n", 2, "class attribute CACHE"),
    ("def __iter__(self):\n        return iter([])\n", 2, "special method __iter__"),
    ("def __init__(self):\n        self.n = 0\n\n    def show(self):\n        return repr(self)\n", 6, "repr(self)"),
    ("def __init__(self):\n        self.inner = Other()\n", 1, "fields holding instances"),  # part 2 of docs/hierarchies.md
    ("def __init__(self):\n        self.n = 0\n\n    def __eq__(self, o):\n        return True\n\n    def __hash__(self):\n        return hash(self.n)\n", 9, "__hash__ calls hash()"),
    ("def __init__(self):\n        self.n = 0\n\n    def drop(self):\n        del self.n\n", 6, "del self.n"),
    ("def __init__(self):\n        self.n = 0\n\n    def d(self):\n        return self.__dict__\n", 6, "__dict__"),
    ("def same(self, o):\n        return self is o\n", 3, "self is ..."),
])
def test_each_rule_refuses_a_class_at_its_line(tmp_path, body, line, what):
    unit = tmp_path / "unit.py"
    unit.write_text(f"class Box:\n    {body}\n\nclass Other:\n    pass\n\n\nREGISTRY = []\n\n\ndef keep(x):\n    REGISTRY.append(x)\n")
    report = analyze.analyze_unit(str(unit), ["Box"], matrix=MATRIX)
    found = [(f["line"], f["what"]) for f in report["findings"] if f["kind"] == "blocks" and "Box" in f["functions"]]
    assert (line, what) in found, found
    assert report["verdict"] == analyze.BLOCKED


@pytest.mark.parametrize(("body", "what"), [
    ("def __init__(self):\n        self.items = []\n\n    def f(self):\n        return {'k': self.items}\n", "field items"),
    ("def __init__(self):\n        self.items = []\n\n    def f(self):\n        if (xs := self.items):\n            return xs\n", "field items"),
    ("def __init__(self):\n        self.items = []\n\n    def f(self):\n        a, b = self.items, 1\n        return a\n", "field items"),
    ("def __init__(self):\n        self.items = []\n\n    def f(self):\n        return map(str, self.items)\n", "field items"),
    ("def __init__(self):\n        self.d = {}\n\n    def f(self):\n        return self.d.keys()\n", "field d"),
    ("def __init__(self):\n        self.items = []\n\n    def f(self):\n        return (x for x in self.items)\n", "field items"),
    ("def __init__(self):\n        self.items = []\n\n    def f(self):\n        return lambda: self.items\n", "field items"),
    ("def __init__(self):\n        self.n = 0\n\n    def f(self):\n        return [self]\n", "self passed on"),
    ("def __init__(self):\n        self.n = 0\n\n    def f(self):\n        print(self)\n", "self passed on"),
    ("def __init__(self):\n        self.n = 0\n\n    def f(self):\n        REGISTRY.append(1)\n", "record"),
    ("def __init__(self):\n        self.n = 0\n\n    def f(self):\n        keep(1)\n", "record"),
    ("X = 1\n\n    def f(self):\n        Box.X = 2\n", "class attribute X"),
    ("def __init__(self):\n        self.n = 0\n\n    def f(self, acc=[]):\n        return 1\n", "mutable default"),
    ("def __init__(self, *args):\n        self.n = 0\n", "*args"),
    ("def __init__(self):\n        self.items = []\n\n    def f(self, x: list):\n        self.items.append(x)\n", "field items"),
    ("def __init__(self, xs: list):\n        self.items = xs or []\n", "field items"),
    ("def __init__(self, xs: list):\n        self.items = [xs]\n", "field items"),
    ("def __init__(self):\n        self.a = []\n        self.b = self.a\n", "field a"),
    ("def __init__(self):\n        self.n = 0\n\n    def poke(self, other):\n        other.extra = 1\n", "attribute extra"),
])
def test_ways_a_field_or_self_could_be_shared_are_refused(tmp_path, body, what):
    unit = tmp_path / "unit.py"
    unit.write_text(f"class Box:\n    {body}\n\nREGISTRY = []\n\n\ndef keep(x):\n    REGISTRY.append(x)\n")
    report = analyze.analyze_unit(str(unit), ["Box"], matrix=MATRIX)
    found = [f["what"] for f in report["findings"] if f["kind"] == "blocks" and "Box" in f["functions"]]
    assert what in found, found


def test_plain_classes_that_share_nothing_are_accepted(tmp_path):
    unit = tmp_path / "unit.py"
    unit.write_text(textwrap.dedent("""\
        class Point:
            def __init__(self, x, y):
                self.x = x
                self.y = y

            def norm2(self):
                return self.x * self.x + self.y * self.y


        class Bag:
            def __init__(self):
                self.items = []
                self.__n = 0

            def add(self, x: int) -> None:
                self.items.append(x)
                self.__n += 1

            def total(self) -> int:
                return self._sum(self.items)

            def _sum(self, xs) -> int:
                return sum(xs)

            def biggest(self) -> int:
                return max(self.items)

            def sorted_copy(self) -> list:
                return sorted(self.items, key=lambda v: -v)
        """))
    report = analyze.analyze_unit(str(unit), ["Point", "Bag"], matrix=MATRIX)
    assert report["verdict"] != analyze.BLOCKED, report["findings"]
    assert report["classes"]["Point"]["kinds"] == {"x": "untyped", "y": "untyped"}
    assert report["classes"]["Bag"]["fields"] == ["items", "_Bag__n"]


def test_rows_a_class_builds_itself_in_a_list_of_lists_field_are_accepted(tmp_path):
    unit = tmp_path / "unit.py"
    unit.write_text(textwrap.dedent("""\
        class Grid:
            def __init__(self, n: int) -> None:
                self.cells: list[list[int]] = [[0, 0], [0, 0]]
                for _ in range(n):
                    self.cells.append([0 for _ in range(n)])

            def put(self, i: int, n: int) -> None:
                self.cells[i] = [n] * 2
                self.cells.insert(0, [n, n])
                self.cells.extend([[n], list(range(n))])


        class Cube:
            def __init__(self) -> None:
                self.cells: list[list[list[int]]] = [[[0]]]

            def add(self, n: int) -> None:
                self.cells.append([[n] * 2 for _ in range(2)])
                self.cells.append([[n * 2, 1]] * 2)
        """))
    report = analyze.analyze_unit(str(unit), ["Grid", "Cube"], matrix=MATRIX)
    assert not [f for f in report["findings"] if f["kind"] == "blocks"], report["findings"]


@pytest.mark.parametrize(("body", "line"), [
    ("self.d: dict[int, list[int]] = {}\n\n    def put(self, k: int) -> None:\n        self.d[k] = [k, k]\n", 6),  # a dict's values are not rows
    ("self.d: dict[int, list[int]] = {}\n\n    def put(self, k: int) -> None:\n        self.d.setdefault(k, [])\n", 6),
    ("self.rows: list[list[int]] = []\n\n    def put(self, xs: list[int]) -> None:\n        self.rows.append(xs)\n", 6),  # the caller's list
    ("self.rows: list[list[int]] = []\n\n    def put(self, xs: list[int]) -> None:\n        self.rows.append([xs])\n", 6),  # a row holding it
    ("self.rows: list[list[int]] = []\n\n    def put(self, k: int) -> None:\n        self.rows.append({k: 1})\n", 6),  # not a list
    ("self.rows = set()\n\n    def put(self, k: int) -> None:\n        self.rows.add([k])\n", 6),
    ("self.rows: list = []\n\n    def put(self, k: int) -> None:\n        self.rows.append([[[k]]])\n", 6),  # four levels: a port stops at three
    ("self.rows: list = [[[[0]]]]\n", 3),
    ("self.rows: list = []\n\n    def put(self, k: int) -> None:\n        self.rows.append([[[k] * 2]])\n", 6),
])
def test_elements_that_are_not_rows_the_class_builds_stay_refused(tmp_path, body, line):
    unit = tmp_path / "unit.py"
    unit.write_text(f"class Box:\n    def __init__(self) -> None:\n        {body}")
    report = analyze.analyze_unit(str(unit), ["Box"], matrix=MATRIX)
    found = [(f["line"], f["why"]) for f in report["findings"] if f["kind"] == "blocks"]
    assert any(ln == line and "mutable element" in why for ln, why in found), found


@pytest.mark.parametrize(("body", "extra", "what"), [
    ("def __init__(self):\n        self.a = []\n        self.b = []\n\n    def f(self):\n        return max(self.a, self.b)\n", "", "field a"),
    ("def __init__(self):\n        self.items = []\n\n    def f(self):\n        return sum([], self.items)\n", "", "field items"),
    ("def __init__(self):\n        self.items = []\n\n    def f(self):\n        return sorted(self.items)\n", "def sorted(xs):\n    return xs\n", "field items"),
    ("def __init__(self):\n        self.items = []\n\n    def update(self, xs):\n        return 1\n\n    def leak(self, o):\n        return o.update(self.items)\n", "", "field items"),
    ("def __init__(self):\n        self.items = []\n\n    def f(self, o):\n        return getattr(o, 'items')\n", "", "getattr()"),
    ("def __init__(self):\n        self.items = []\n", "def leak(b):\n    return b.items\n", "field items"),
    ("def __init__(self):\n        self.items = []\n", "def poke(b):\n    setattr(b, 'extra', 1)\n", "setattr()"),
    ("X = 1\n", "B = Box\n\n\ndef f():\n    B.X = 2\n", "class attribute X"),
])
def test_edges_of_the_allowed_positions_are_closed(tmp_path, body, extra, what):
    unit = tmp_path / "unit.py"
    unit.write_text(f"class Box:\n    {body}\n\n{extra}")
    report = analyze.analyze_unit(str(unit), ["Box"], matrix=MATRIX)
    found = [f["what"] for f in report["findings"] if f["kind"] == "blocks" and "Box" in f["functions"]]
    assert what in found, found


def test_reading_a_container_in_the_usual_ways_is_accepted(tmp_path):
    unit = tmp_path / "unit.py"
    unit.write_text(textwrap.dedent("""\
        class Vec:
            def __init__(self, xs=None):
                self.xs = list(xs) if xs is not None else []
                self.d = {}

            def norm2(self) -> float:
                return sum(x * x for x in self.xs)

            def empty(self) -> bool:
                return not self.xs

            def any_big(self) -> bool:
                return any(x > 10 for x in self.xs)

            def show(self) -> str:
                return ", ".join(str(x) for x in self.xs) + f" {self.xs}"

            def pairs(self) -> int:
                total = 0
                for i, x in enumerate(self.xs):
                    total += i * x
                for k, v in self.d.items():
                    total += v
                return total + sum(self.d.values())

            def __add__(self, other):
                return Vec([a + b for a, b in zip(self.xs, other.xs)])

            def first(self):
                return self.xs[0] if self.xs else None
        """))
    report = analyze.analyze_unit(str(unit), ["Vec"], matrix=MATRIX)
    assert report["verdict"] != analyze.BLOCKED, [(f["line"], f["what"], f["why"]) for f in report["findings"] if f["kind"] == "blocks"]


def test_a_method_changing_another_instance_is_refused(tmp_path):
    unit = tmp_path / "unit.py"
    unit.write_text(textwrap.dedent("""\
        class Mut:
            def __init__(self, x: int):
                self.x = x
                self.items = []

            def steal(self, other: "Mut"):
                other.x = 0

            def take(self, other: "Mut"):
                other.items.append(1)
        """))
    report = analyze.analyze_unit(str(unit), ["Mut"], matrix=MATRIX)
    found = [(f["line"], f["what"]) for f in report["findings"] if f["kind"] == "blocks"]
    assert (7, "attribute x") in found and (10, "field items") in found, found


def test_fields_from_arithmetic_on_scalar_fields_or_annotated_are_scalar(tmp_path):
    unit = tmp_path / "unit.py"
    unit.write_text(textwrap.dedent("""\
        class Ring:
            def __init__(self, n: int):
                self.n = n
                self.rear = 0
                self.label: str = ""

            def step(self):
                self.rear = (self.rear + 1) % self.n

            def name(self, word: str):
                self.label = self.label + " " + word if self.label else word
        """))
    report = analyze.analyze_unit(str(unit), ["Ring"], matrix=MATRIX)
    assert not [f for f in report["findings"] if f["kind"] == "blocks"], report["findings"]


def test_an_immutable_annotation_does_not_make_a_callers_list_the_classs_own(tmp_path):
    unit = tmp_path / "unit.py"
    unit.write_text(textwrap.dedent("""\
        class Bag:
            def __init__(self, items: list[str]):
                self.items: tuple[str, ...] = items
        """))
    report = analyze.analyze_unit(str(unit), ["Bag"], matrix=MATRIX)
    assert any(f["kind"] == "blocks" and "keeps the caller's" in f["why"] for f in report["findings"]), report["findings"]


def test_a_field_from_a_parameter_rebound_in_the_body_or_handed_to_a_new_instance_is_refused(tmp_path):
    unit = tmp_path / "unit.py"
    unit.write_text(textwrap.dedent("""\
        class C:
            def __init__(self, items: None = None):
                if items is None:
                    items = []
                self.items = items


        class D:
            def __init__(self):
                self.items = []

            def clone(self) -> "D":
                return D(self.items)
        """))
    report = analyze.analyze_unit(str(unit), ["C", "D"], matrix=MATRIX)
    why = [f["why"] for f in report["findings"] if f["kind"] == "blocks"]
    assert any("is given another value" in w for w in why) and any("hands the field's container" in w for w in why), why


def test_a_module_level_list_stored_in_a_field_is_refused_and_a_local_of_its_name_is_not(tmp_path):
    unit = tmp_path / "unit.py"
    unit.write_text(textwrap.dedent("""\
        ROW: list[int] = [0, 0]
        PAIR = (1, 2)
        MADE: list[int] = list(range(3))
        A, B = [1], (2,)
        C, *R = 1, 2, 3


        class Grid:
            def __init__(self) -> None:
                self.cells: list[list[int]] = [ROW]
                self.other: list[list[int]] = []
                self.pairs: list[tuple[int, int]] = [PAIR]

            def add(self) -> None:
                self.other.append(ROW)
                self.other.append([ROW[0], 1])

            def local(self) -> None:
                ROW = [1]
                self.other.append(ROW)

            def more(self) -> None:
                self.other.append(MADE)
                self.other.append(A)
                self.pairs.append(B)
                self.other.append(R)
        """))
    report = analyze.analyze_unit(str(unit), ["Grid"], matrix=MATRIX)
    found = sorted(f["line"] for f in report["findings"] if f["kind"] == "blocks")
    # the field built with ROW, ROW, MADE (annotated a list) and A appended; not PAIR, B, a copy, or the local
    assert found == [10, 15, 23, 24, 26], report["findings"]


def test_a_field_annotated_deeper_than_three_lists_is_refused(tmp_path):
    unit = tmp_path / "unit.py"
    unit.write_text(textwrap.dedent("""\
        class Deep:
            def __init__(self) -> None:
                self.c: list[list[list[list[int]]]] = []
                self.ok: "list[list[list[int]]] | None" = None


        class FromParam:
            def __init__(self, c: list[list[list[list[int]]]]) -> None:
                self.c = list(c)


        class ReadsIt:
            def __init__(self) -> None:
                self.n = 0

            def total(self, cube: list[list[list[list[int]]]]) -> int:
                return len(cube)


        class LenOnly:
            def __init__(self, cube: list[list[list[list[int]]]]) -> None:
                self.n = len(cube)


        class Loop:
            def __init__(self, cube: list[list[list[list[int]]]]) -> None:
                self.c: list = []
                for plane in cube:
                    self.c.append([list(r) for r in plane])


        class Shallow:
            def __init__(self, cube: list[list[list[list[int]]]]) -> None:
                self.sizes = []
                for plane in cube:
                    self.sizes.append(len(plane))
                self.idx = [i for i in range(len(cube))]
                self.lens = [len(p) for p in cube]
                n = len(cube)
                self.zeros = [0] * n
                self.flat: list[int] = [x for p in cube for q in p for r in q for x in r]


        class Biggest:
            def __init__(self, planes: list[list[list[list[int]]]]) -> None:
                self.c = []
                self.c.append(max(planes, key=len))


        class InBody:
            cube: list[list[list[list[int]]]]

            def __init__(self) -> None:
                self.cube = []
        """))
    report = analyze.analyze_unit(str(unit), ["Deep", "FromParam", "ReadsIt", "LenOnly", "Loop", "Shallow", "Biggest", "InBody"], matrix=MATRIX)
    found = sorted((f["line"], f["what"]) for f in report["findings"] if f["kind"] == "blocks" and "levels of lists" in f["why"])
    assert found == [(3, "field c"), (8, "parameter c"), (26, "parameter cube"), (45, "parameter planes"), (51, "field cube")], found  # not ReadsIt, LenOnly or Shallow: they keep no deep list


@pytest.mark.parametrize("body", [
    "g = G\n        h = g\n        h.append(k)",
    "g: list[int] = G\n        g.append(k)",
    "g = G\n        g += [k]",
    "g, h = G, 0\n        g.append(k)",
    "(y := G).append(k)",
])
def test_a_module_global_changed_through_a_local_is_mutable_state(tmp_path, body):
    unit = tmp_path / "unit.py"
    unit.write_text("G: list[int] = []\n\n\nclass Box:\n    def __init__(self, n: int) -> None:\n        self.n: int = n\n\n"
                    f"    def get(self, k: int) -> int:\n        {body}\n        return self.n\n")
    report = analyze.analyze_unit(str(unit), ["Box"], matrix=MATRIX)
    assert any("reads mutable module state (G)" in f["why"] for f in report["findings"] if f["kind"] == "blocks"), report["findings"]


@pytest.mark.parametrize("body", [
    "g = G\n        g = g + (k,)",  # rebinding a tuple is not changing it
    "x = N\n        x = x + 1",
    "x = N\n        x += k\n        s = S\n        s += '!'",  # += on an int or a str rebinds
])
def test_rebinding_a_local_bound_to_a_global_is_not_changing_it(tmp_path, body):
    unit = tmp_path / "unit.py"
    unit.write_text("G = (1, 2)\nN = 3\nS = 'box'\n\n\nclass Box:\n    def __init__(self, n: int) -> None:\n        self.n: int = n\n\n"
                    f"    def get(self, k: int) -> int:\n        {body}\n        return self.n\n")
    report = analyze.analyze_unit(str(unit), ["Box"], matrix=MATRIX)
    assert not any("mutable module state" in f["why"] for f in report["findings"]), report["findings"]


def test_a_parameter_named_like_a_global_is_the_callers(tmp_path):
    unit = tmp_path / "unit.py"
    unit.write_text("G: list[int] = []\n\n\ndef put(G: list[int], k: int) -> None:\n    g = G\n    g.append(k)\n\n\n"
                    "def get(k: int) -> int:\n    return len(G) + k\n")
    report = analyze.analyze_unit(str(unit), ["get"], matrix=MATRIX)
    assert not any("mutable module state" in f["why"] for f in report["findings"]), report["findings"]


@pytest.mark.parametrize("body", [
    "self.cells += [ROW]",
    "self.cells = [ROW] * 3",
    "self.cells = [[0] * 2] * 3",  # one row, three times
    "self.cells = [ROW for _ in range(3)]",
    "self.cells.append(ROW if k else [1])",
    "self.cells.append((ROW, 1))",
    "r = ROW\n        self.cells.append(r)",
    "self.cells[0][0] = ROW",
    "self.cells.append(TABLE[0])",
    "self.cells.append(grid[0])",  # a row of a parameter
    "self.cells.extend([ROW for _ in range(2)])",
    "[ROW for ROW in range(2)]\n        self.cells.append(ROW)",  # a comprehension's ROW is not the module's
    "self.cells = [[0] * k] * k",  # one row, k times
    "row = [0] * k\n        self.cells = [row] * k",
    "self.cells.append(CONFIG['rows'])",
    "self.cells[:] = TABLE",  # the rows, shared
    "self.cells[:] = grid",
])
def test_each_way_of_storing_a_shared_list_in_a_field_is_refused(tmp_path, body):
    unit = tmp_path / "unit.py"
    unit.write_text(textwrap.dedent("""\
        ROW: list[int] = [0, 0]
        TABLE = [[1, 2], [3, 4]]
        CONFIG = {"name": 1, "rows": [1, 2]}


        class Grid:
            def __init__(self) -> None:
                self.cells: list[list[int]] = [[0, 0]]

            def put(self, k: int, grid: list[list[int]]) -> None:
                BODY
        """).replace("BODY", body))
    report = analyze.analyze_unit(str(unit), ["Grid"], matrix=MATRIX)
    assert any(f["kind"] == "blocks" and "field cells" in f["what"] for f in report["findings"]), report["findings"]


@pytest.mark.parametrize("body", [
    "self.cells.append([k] if k else [])",  # a row of its own either way
    "self.cells += [[k, k]]",
    "self.cells = [[0] * 2 for _ in range(3)]",
    "self.cells = [list(r) for r in TABLE]",
    "self.cells.append(list(TABLE[0]))",
    "self.cells.append(TABLE[0][:])",
    "self.cells.append([TABLE[0][0], k])",
    "r = [k]\n        self.cells.append(r)",
    "self.cells.append([x for x in grid[0]])",
    "self.n = (k, 1)",
    "r = [k, k] if k > 0 else [0, 0]\n        self.cells.append(r)",
    "r = TABLE[0][:] if k else [0]\n        self.cells.append(r)",
    "cur = START\n        for _ in range(k):\n            cur = [cur[0] + 1, cur[1]]\n            self.cells.append(cur)",
    "self.names.append(CONFIG['name'])",
    "self.names.append(LEVELS[0])",
    "self.cells = [[k] for ROW in range(3)]",
    "self.cells = [ROW for ROW in range(3)]",  # its own ROW: ints
    "self.cells[0][:] = START",
])
def test_rows_of_its_own_and_copies_are_not_refused(tmp_path, body):
    unit = tmp_path / "unit.py"
    unit.write_text(textwrap.dedent("""\
        TABLE = [[1, 2], [3, 4]]
        START = [0, 0]
        ROW = [1, 2]
        CONFIG = {"name": "grid", "sizes": [1, 2, 3]}
        LEVELS = [1, 2, [3, 4]]


        class Grid:
            def __init__(self) -> None:
                self.cells: list[list[int]] = [[0, 0]]
                self.names: list[int | str] = []
                self.n = (0, 0)

            def put(self, k: int, grid: list[list[int]]) -> None:
                BODY
        """).replace("BODY", body))
    report = analyze.analyze_unit(str(unit), ["Grid"], matrix=MATRIX)
    assert not any(f["kind"] == "blocks" for f in report["findings"]), report["findings"]


# ---------------------------------------------------------------------------------------------
# Class hierarchies (docs/hierarchies.md, #85)
# ---------------------------------------------------------------------------------------------


def test_a_closed_hierarchy_is_judged_whole_each_class_with_what_it_inherits():
    report = analyze.analyze_unit(str(FIXTURES / "expr_hierarchy.py"), None, matrix=MATRIX, described={"functions": {}, "skipped": {}})
    classes = report["classes"]
    assert {n: c["base"] for n, c in classes.items()} == {"Expr": None, "Lit": "Expr", "Add": "Expr", "Neg": "Lit"}
    # Fields in the order vars(obj) has: the base's __init__ in place of its call.
    assert classes["Lit"]["fields"] == ["line", "v"] and classes["Add"]["fields"] == ["a", "line", "b"]
    assert classes["Neg"]["fields"] == ["line", "v"]  # no __init__ of its own: Lit's
    # Inherited methods are the class's; `super().m()` targets are not listed.
    assert classes["Neg"]["methods"] == ["__init__", "describe", "eval", "same"]
    # Nothing refuses it: the hierarchy is portable (#85).
    assert not [f for f in report["findings"] if f["kind"] == "blocks"], report["findings"]
    assert report["verdict"] == analyze.PORTABLE and report["ported_classes"] == ["Add", "Expr", "Lit", "Neg"]
    # Naming one class judges its whole hierarchy.
    named = analyze.analyze_unit(str(FIXTURES / "expr_hierarchy.py"), ["Neg"], matrix=MATRIX)
    assert sorted(named["classes"]) == ["Add", "Expr", "Lit", "Neg"]


_BASE = "class Expr:\n    def __init__(self, n: int):\n        self.n = n\n\n    def get(self) -> int:\n        return self.n\n\n\n"


@pytest.mark.parametrize(("source", "line", "what"), [
    (_BASE + "class Other:\n    pass\n\n\nclass Lit(Expr, Other):\n    pass\n", 13, "multiple inheritance"),
    ("import json\n\n\nclass Expr(json.JSONEncoder):\n    pass\n\n\nclass Lit(Expr):\n    pass\n", 4, "inheritance"),  # abc.ABC is the one exception
    (_BASE + "class Lit(Expr):\n    def __init_subclass__(cls):\n        pass\n", 10, "__init_subclass__"),
    (_BASE + "class Lit(Expr):\n    def __init__(self, n: int):\n        if n:\n            super().__init__(n)\n", 12, "super().__init__"),
    (_BASE + "class Lit(Expr):\n    def __init__(self, n: int):\n        super().__init__(n)\n        super().__init__(n)\n", 12, "super().__init__"),
    (_BASE + "class Lit(Expr):\n    def __init__(self, v: int):\n        self.v = v\n", 6, "field n"),
    (_BASE + "class Lit(Expr):\n    def get(self) -> int:\n        return super().size()\n", 11, "super().size"),
    (_BASE + "class Lit(Expr):\n    def get(self) -> int:\n        return super(Lit, self).get()\n", 11, "super()"),
    (_BASE + "class Lit(Expr):\n    pass\n\n\ndef kind(x):\n    return isinstance(x, (Lit, int))\n", 14, "isinstance()"),
    ("class Expr:\n    def __init__(self, n: int):\n        n = n + 1\n        self.n = n\n\n\nclass Lit(Expr):\n    def __init__(self, n: int):\n"
     "        super().__init__(n)\n", 9, "super().__init__"),
    (_BASE + "class Lit(Expr):\n    CACHE = []\n", 10, "class attribute CACHE"),
    # Review of #150: what the one flattened class would get wrong.
    (_BASE + "class Lit(Expr):\n    def __init__(self, n: int):\n        super().__init__(n)\n        self.__k = n\n", 12, "private name __k"),
    ("class A:\n    def __init__(self, n: int):\n        self.n = n\n\n    def m(self) -> int:\n        return 1\n\n\nclass B(A):\n    def m(self) -> int:\n"
     "        return super().m() + 1\n\n\nclass C(B):\n    def m(self) -> int:\n        return super().m() * 2\n\n    def m__A(self) -> int:\n"
     "        return 100\n", 11, "method m__A"),
    ("class A:\n    def __init__(self, n: int):\n        self.n = n\n\n    def kind(self) -> str:\n        return 'a'\n\n\nclass B(A):\n    kind = 'b'\n",
     9, "class attribute kind"),
    (_BASE + "class Lit(Expr):\n    def get(self) -> int:\n        f = lambda: super().get()\n        return f()\n", 11, "super()"),
    (_BASE + "class Lit(Expr):\n    pass\n\n\nKINDS = (Lit,)\n\n\ndef kind(x):\n    return isinstance(x, KINDS + (int,))\n", 17, "isinstance()"),
    (_BASE + "class Lit(Expr):\n    def same(self, o) -> bool:\n        kinds = (Lit, int)\n        return isinstance(o, kinds)\n", 12, "isinstance()"),
    (_BASE + "class Lit(Expr):\n    pass\n\n\ndef kind(x, cls):\n    return isinstance(x, cls)\n", 14, "isinstance()"),
])
def test_what_keeps_a_hierarchy_out_refuses_every_class_of_it(tmp_path, source, line, what):
    unit = tmp_path / "unit.py"
    unit.write_text(source)
    report = analyze.analyze_unit(str(unit), ["A" if source.startswith("class A") else "Expr"], matrix=MATRIX)
    found = [(f["line"], f["what"]) for f in report["findings"] if f["kind"] == "blocks"]
    assert (line, what) in found, found
    # The class without the reason is refused with it.
    for name, c in report["classes"].items():
        assert c["verdict"] == analyze.BLOCKED, name
    reasons = {f["why"] for f in report["findings"] if f["kind"] == "blocks" and f["what"] == "hierarchy"}
    assert any(r.startswith("refused with its hierarchy") for r in reasons), reasons


def test_an_argument_the_base_keeps_twice_is_not_judged_as_two_containers(tmp_path):
    """`super().__init__(list(xs))` into a base keeping `items` in two fields: one list in Python,
    so not two containers the class owns (review of #150). Bound once, it is what the base
    receives: untyped, as the base on its own judges it (record checks it holds immutable values)."""
    unit = tmp_path / "unit.py"
    unit.write_text("class Base:\n    def __init__(self, items):\n        self.a = items\n        self.b = items\n\n\n"
                    "class Sub(Base):\n    def __init__(self, xs: list):\n        super().__init__(list(xs))\n")
    report = analyze.analyze_unit(str(unit), ["Sub"], matrix=MATRIX)
    assert report["classes"]["Sub"]["kinds"] == report["classes"]["Base"]["kinds"] == {"a": "untyped", "b": "untyped"}


def test_a_computed_argument_keeps_the_base_parameters_hint(tmp_path):
    unit = tmp_path / "unit.py"
    unit.write_text("def width(s: str) -> int:\n    return len(s)\n\n\nclass Base:\n    def __init__(self, n: int):\n        self.n = n\n        self.m = n\n\n\n"
                    "class Sub(Base):\n    def __init__(self, s: str):\n        super().__init__(width(s))\n\n\n"
                    "class Two(Base):\n    def __init__(self, x: int):\n        super().__init__(x + 1)\n")
    report = analyze.analyze_unit(str(unit), ["Base"], matrix=MATRIX)
    assert report["classes"]["Sub"]["kinds"] == report["classes"]["Two"]["kinds"] == {"n": "scalar", "m": "scalar"}
    assert not [f for f in report["findings"] if f["kind"] == "blocks"], report["findings"]


def test_a_wide_hierarchy_is_judged_once_per_class(tmp_path):
    import time

    unit = tmp_path / "unit.py"
    unit.write_text("class Root:\n    def __init__(self, n: int):\n        self.n = n\n" + "".join(
        f"\n\nclass C{i}(Root):\n    def get(self) -> int:\n        return self.n + {i}\n" for i in range(40)))
    start = time.perf_counter()
    report = analyze.analyze_unit(str(unit), ["Root"], matrix=MATRIX)
    assert len(report["classes"]) == 41
    assert time.perf_counter() - start < 6, "each class's plan is built once, not once per sibling"


@pytest.mark.parametrize(("arg", "what"), [("self.twice()", "__init__ calls a method"), ("len(str(self))", "self escapes __init__")])
def test_a_computed_argument_to_the_base_is_still_judged_in_init(tmp_path, arg, what):
    unit = tmp_path / "unit.py"
    unit.write_text("class A:\n    def __init__(self, n: int):\n        self.n = n\n\n    def twice(self) -> int:\n        return 2\n\n\n"
                    f"class B(A):\n    def __init__(self):\n        super().__init__({arg})\n")
    report = analyze.analyze_unit(str(unit), ["A"], matrix=MATRIX)
    assert (11, what) in {(f["line"], f["what"]) for f in report["findings"] if f["kind"] == "blocks"}, report["findings"]


def test_an_abstract_root_is_a_hierarchy_and_its_abstract_methods_are_left_out(tmp_path):
    """docs/hierarchies.md: ABC (or metaclass=ABCMeta) on the root is no base to carry; an
    @abstractmethod the class leaves unimplemented is no method of it (no instance calls it)."""
    report = analyze.analyze_unit(str(FIXTURES / "abstract_shapes.py"), None, matrix=MATRIX)
    assert report["verdict"] == analyze.PORTABLE and not report["findings"], report["findings"]
    assert report["classes"]["Shape"]["methods"] == ["__init__", "describe"]
    assert report["classes"]["Square"]["methods"] == ["__init__", "area", "describe"]
    meta = tmp_path / "meta.py"
    meta.write_text("import abc\n\n\nclass Base(metaclass=abc.ABCMeta):\n    def __init__(self, n: int):\n        self.n = n\n\n"
                    "    @abc.abstractmethod\n    def f(self) -> int:\n        raise NotImplementedError\n\n\n"
                    "class A(Base):\n    def f(self) -> int:\n        return self.n + 1\n")
    assert analyze.analyze_unit(str(meta), None, matrix=MATRIX)["verdict"] == analyze.PORTABLE


def test_a_base_only_its_subclasses_use_is_a_union_too():
    """docs/hierarchies.md, part 3: a base whose subclasses are used through their own types alone
    (no field, parameter or result typed with it, no isinstance on it) is ported as part 1's union,
    as any closed hierarchy; a function taking one of its classes is left out, as for any hierarchy."""
    report = analyze.analyze_unit(str(FIXTURES / "static_shapes.py"), None, matrix=MATRIX)
    assert report["verdict"] == analyze.PORTABLE, report["findings"]
    assert sorted(report["classes"]) == ["Circle", "Shape", "Square"]
    assert report["classes"]["Circle"]["methods"] == ["__init__", "area", "describe"]
    assert report["classes"]["Square"]["methods"] == ["__init__", "area", "describe"]  # its own describe, calling super()'s
    assert sorted(report["left_out"]) == ["circle_area"] and sorted(report["ported_classes"]) == ["Circle", "Shape", "Square"]


@pytest.mark.parametrize("source, why", [
    # super() reaching an abstract method: its body is a placeholder.
    ("from abc import ABC, abstractmethod\n\n\nclass Base(ABC):\n    def __init__(self, n: int):\n        self.n = n\n\n"
     "    @abstractmethod\n    def f(self) -> int:\n        return 0\n\n\nclass A(Base):\n    def f(self) -> int:\n        return super().f() + self.n\n",
     "Base.f is abstract"),
    # An ABC that is not abc's.
    ("from json import JSONEncoder as ABC\n\n\nclass Base(ABC):\n    def __init__(self, n: int):\n        self.n = n\n\n\n"
     "class A(Base):\n    def get(self) -> int:\n        return self.n\n", "`ABC` is not abc's"),
    # Another decorator over @abstractmethod may drop the mark: judged as any decorated method.
    ("from abc import ABC, abstractmethod\n\n\ndef plain(fn):\n    return fn\n\n\nclass Base(ABC):\n    def __init__(self, n: int):\n        self.n = n\n\n"
     "    @plain\n    @abstractmethod\n    def f(self) -> int:\n        return 0\n\n\nclass A(Base):\n    def f(self) -> int:\n        return self.n\n",
     "@plain is not in this version"),
    # A class of the unit named ABC shadows abc's: it is a base like any other (here, one whose
    # field the subclass never assigns).
    ("from abc import ABC\n\n\nclass ABC:\n    def __init__(self):\n        self.x = 1\n\n    def hello(self) -> int:\n        return self.x\n\n\n"
     "class Base(ABC):\n    def __init__(self, n: int):\n        self.n = n\n\n\nclass Leaf(Base):\n    pass\n",
     "which Base's __init__ never assigns"),
    # A star import may rebind abc's names.
    ("from abc import ABC, abstractmethod\nfrom json import *\n\n\nclass Base(ABC):\n    def __init__(self, n: int):\n        self.n = n\n\n\n"
     "class A(Base):\n    def get(self) -> int:\n        return self.n\n", "is given another value in the unit"),
    # A lone abstract class: no subclass, so no hierarchy.
    ("from abc import ABC\n\n\nclass Only(ABC):\n    def __init__(self, n: int):\n        self.n = n\n\n    def get(self) -> int:\n        return self.n\n",
     "a base from outside the unit"),
])
def test_an_abstract_hierarchy_the_port_cannot_take_is_refused(tmp_path, source, why):
    unit = tmp_path / "unit.py"
    unit.write_text(source)
    report = analyze.analyze_unit(str(unit), None, matrix=MATRIX)
    reasons = " ".join(f["why"] for f in report["findings"] if f["kind"] == "blocks") + " ".join(report["left_out"].values())
    assert why in reasons, report


# Part 2 of docs/hierarchies.md: fields holding instances, through an arena (#85, step 5a).
def _graph_blocks(tmp_path, source: str) -> list[dict]:
    """Every block of the unit: each of its classes and functions named, so a blocked one keeps
    its findings rather than being left out."""
    unit = tmp_path / "unit.py"
    unit.write_text(source)
    names = [n.name for n in ast.parse(source).body if isinstance(n, (ast.ClassDef, ast.FunctionDef))]
    report = analyze.analyze_unit(str(unit), names, matrix=MATRIX)
    return [f for f in report["findings"] if f["kind"] == "blocks"]


def test_a_tree_of_immutable_instances_is_judged_a_graph():
    """Fields holding instances, None or a tuple of them; a method returning a field, an instance
    it was given or a new one: nothing refuses them. The functions taking them (pick, double) take
    the arena, and a graph class outside the hierarchy (Pair) builds its nodes in it: part 1's
    rule for a function using a hierarchy's instances is not theirs."""
    report = analyze.analyze_unit(str(FIXTURES / "graph_expr.py"), None, matrix=MATRIX)
    assert [f for f in report["findings"] if f["kind"] == "blocks"] == [] and report["left_out"] == {}, report
    assert {n for n, c in report["classes"].items() if c["verdict"] == "portable"} == {"Expr", "Lit", "Add", "Pair"}, report["classes"]


def test_a_graph_class_passes_self_on_as_a_node():
    """A graph class's `self` is a node: passed to a constructor or chosen by a conditional, its
    port passes `me` on, so part 1's rule for `self` passed on is not its (graph_share's combine
    and pick)."""
    report = analyze.analyze_unit(str(FIXTURES.parent / "hierarchies" / "graph_share.py"), None, matrix=MATRIX)
    assert [f for f in report["findings"] if f["kind"] == "blocks"] == [], report["findings"]
    assert {n for n, c in report["classes"].items() if c["verdict"] == "portable"} == {"Expr", "Lit", "Add"}, report["classes"]


def test_a_class_not_of_a_graph_still_may_not_pass_self_on(tmp_path):
    unit = tmp_path / "plain.py"
    unit.write_text("class P:\n    def __init__(self, v: int):\n        self.v = v\n\n    def me(self) -> list:\n        return [self]\n")
    report = analyze.analyze_unit(str(unit), None, matrix=MATRIX)
    assert any(f["what"] == "self passed on" for f in report["findings"] if f["kind"] == "blocks"), report["findings"]


def _graph_unit(tmp_path, extra: str):
    unit = tmp_path / "graph_unit.py"
    unit.write_text((FIXTURES / "graph_expr.py").read_text() + extra)
    return unit


def test_a_class_taking_graph_instances_is_refused(tmp_path):
    """A class that is not a graph class, but whose method takes or returns their instances, would
    take the arena: bridge does not bind it, so analyze blocks it (review of #165)."""
    unit = _graph_unit(tmp_path, "\n\nclass Evaluator:\n    def run(self, e: Expr) -> int:\n        return e.eval()\n")
    report = analyze.analyze_unit(str(unit), None, matrix=MATRIX)
    assert report["left_out"] == {"Evaluator": f"graph_unit.py:52: fields holding instances: {graphs.NO_ARENA_METHODS}"}, report["left_out"]


@pytest.mark.parametrize("extra, refused", [
    # a method of the hierarchy: refused, and its hierarchy with it, as bridge would leave them out
    ("\n\nclass Neg(Expr):\n    def __init__(self, a: Expr):\n        self.a = a\n\n"
     "    def both(self) -> tuple[Expr, Expr]:\n        return (self, self.a)\n", "Neg"),
    ("\n\nclass Neg(Expr):\n    def __init__(self, a: Expr):\n        self.a = a\n\n"
     "    def all(self, more: list[Expr]) -> int:\n        return len(more)\n", "Neg"),
    # a function: refused alone
    ("\n\ndef count(es: list[Expr]) -> int:\n    return len(es)\n", "count"),
])
def test_a_container_of_nodes_bridge_does_not_convert_is_refused(tmp_path, extra, refused):
    """A parameter or result holding nodes in a container no index type takes (a list, a tuple of
    fixed length) is not bridged: analyze refuses it, so bridge does not find nothing to bridge
    after a portable verdict (review of #170). `tuple[Expr, ...]` is taken (Pair, above)."""
    unit = _graph_unit(tmp_path, extra)
    report = analyze.analyze_unit(str(unit), None, matrix=MATRIX)
    if refused == "count":  # a function: left out alone
        left = report["left_out"]
        assert set(left) == {"count"} and "fields holding instances: it " in left["count"] and "no one index type takes" in left["count"], left
        return
    # A hierarchy is ported or refused whole; with it go the class and functions holding its nodes.
    blocks = [f for f in report["findings"] if f["kind"] == "blocks"]
    assert any(f["what"] == "fields holding instances" and "Neg" in f["functions"] and "no one index type takes" in f["why"] for f in blocks), blocks
    assert any(f["what"] == "hierarchy" and {"Expr", "Lit", "Add"} <= set(f["functions"]) and "Neg is refused" in f["why"] for f in blocks), blocks
    assert report["verdict"] == analyze.BLOCKED


def test_a_function_holding_a_class_not_named_says_to_name_its_root(tmp_path):
    """`--fn pick` without the classes: the reason names the hierarchy's root (pick takes Expr),
    says how to name it, and is the arena's, not record's (review of #165)."""
    report = analyze.analyze_unit(str(FIXTURES / "graph_expr.py"), ["pick"], matrix=MATRIX)
    blocks = [f for f in report["findings"] if f["kind"] == "blocks" and "pick" in f["functions"]]
    assert [f["what"] for f in blocks] == ["fields holding instances"], blocks
    assert "holds an instance of Expr, whose classes are not bridged: name Expr too (with --fn)" in blocks[0]["why"], blocks
    assert "record cannot observe" not in blocks[0]["why"]


def test_a_function_may_name_a_parameter_me(tmp_path):
    """Only a graph class's method takes `me`: a function's parameter may be so named (review of #165)."""
    unit = _graph_unit(tmp_path, "\n\ndef twice(me: Expr) -> Expr:\n    return Add(me, me)\n")
    report = analyze.analyze_unit(str(unit), None, matrix=MATRIX)
    assert [f for f in report["findings"] if f["kind"] == "blocks" and "twice" in f["functions"]] == [], report["findings"]
    assert report["functions"]["twice"]["verdict"] == "portable", report["functions"]


@pytest.mark.parametrize("body, builds", [
    ("def f(n: int) -> tuple[Lit, ...]:\n    return tuple(map(Lit, range(n)))\n", True),
    ("MkLit = Lit\n\n\ndef f(n: int) -> Expr:\n    return MkLit(n)\n", True),
    ("def f(e: Lit) -> Expr:\n    return type(e)(1)\n", True),
    ("def f(e: Lit) -> Expr:\n    return e.__class__(1)\n", True),
    ("def g(e: Lit) -> Expr:\n    return type(e)(1)\n\n\ndef f(e: Lit) -> Expr:\n    return g(e)\n", True),
    ("def f(e: Expr) -> bool:\n    return isinstance(e, Lit)\n", False),
    ("def f(e: Lit) -> Lit:\n    x: Lit = e\n    return x\n", False),
])
def test_builders_count_every_way_to_build_a_node(body, builds):
    """A class handed on, aliased, or taken from a value builds a node too: its port takes `mut
    arena` (review of #165); a hint or an isinstance builds nothing."""
    import ast

    tree = ast.parse((FIXTURES / "graph_expr.py").read_text() + "\n\n" + body)
    assert ((None, "f") in graphs.builders({"Expr", "Lit", "Add", "Pair"}, tree)) == builds


NODE = "class Node:\n    def __init__(self, v: int, nxt: \"Node | None\"):\n        self.v = v\n        self.nxt = nxt\n"


@pytest.mark.parametrize(("extra", "what", "why"), [
    ("\n    def bump(self) -> None:\n        self.v = self.v + 1\n", "field v changed", "is assigned or deleted outside __init__"),
    ("\n\ndef relink(n: Node, m: Node) -> None:\n    n.nxt = m\n", "field nxt changed", "`n.nxt` is assigned or deleted outside __init__"),
    ("\n    def drop(self) -> None:\n        del self.nxt\n", "field nxt changed", "is assigned or deleted outside __init__"),
    ("\n\ndef poke(n: Node) -> None:\n    setattr(n, 'v', 1)\n", "setattr()", "changes an attribute by name"),
    ("\n    def same(self, other: \"Node\") -> bool:\n        return self.nxt is other\n", "identity", "compares by identity"),
    ("\n\ndef ident(n: Node) -> int:\n    return id(n)\n", "identity", "id reads an object's identity"),
    ("\n\nEMPTY = Node(0, None)\n", "module-level instance", "builds an instance of Node at module level"),
    ("\n\ndef count(ns: list[Node], n: Node) -> int:\n    return len({n})\n", "identity", "uses an instance as a set member"),
    ("\n\ndef has(d: dict, n: Node) -> bool:\n    return n in d\n", "identity", "uses an instance as a set member"),
    # Review of #161: what holds a node, beyond a bare parameter.
    ("\n\ndef walk(ns: list[Node]) -> int:\n    seen = set()\n    for n in ns:\n        seen.add(n)\n    return len(seen)\n", "identity", "uses an instance as a set member"),
    ("\n\ndef uniq(ns: list[Node]) -> int:\n    return len(set(ns))\n", "identity", "uses an instance as a set member"),
    ("\n\ndef keys(ns: list[Node]) -> int:\n    return len(dict.fromkeys(ns))\n", "identity", "uses an instance as a set member"),
    ("\n    def known(self, seen: set) -> bool:\n        return self.nxt in seen\n", "identity", "uses an instance as a set member"),
    ("\n\ndef local(n: Node) -> int:\n    x = Node(1, None)\n    return hash(x)\n", "identity", "uses an instance as a set member"),
    ("\n\nimport functools\n\n\n@functools.cache\ndef memo(n: Node) -> int:\n    return n.v\n", "identity", "@functools.cache on memo"),
    ("\n\ndef order(ns: list[Node]) -> list:\n    return sorted(ns, key=id)\n", "identity", "id reads an object's identity"),
    ("\n\nimport operator\n\n\ndef same(a: Node, b: Node) -> bool:\n    return operator.is_(a, b)\n", "identity", "operator.is_"),
    ("\n\ndef poke(n: Node) -> None:\n    object.__setattr__(n, 'v', 1)\n", "object.__setattr__()", "changes an attribute by name"),
    ("\n\nif True:\n    EMPTY = Node(0, None)\n", "module-level instance", "builds an instance of Node at module level"),
    ("\n\nprint(E := Node(0, None))\n", "module-level instance", "builds an instance of Node at module level"),
    ("\n    def grow(self, v: int) -> None:\n        self.nxt = Node(v, None)\n", "field nxt changed", "is assigned or deleted outside __init__"),
    # Second round: a node through a call, and what runs at load beyond statements.
    ("\n\ndef walk(ns: list[Node]) -> int:\n    seen = set()\n    for i, n in enumerate(ns):\n        seen.add(n)\n    return len(seen)\n", "identity", "uses an instance as a set member"),
    ("\n\ndef dfs(ns: list[Node]) -> int:\n    seen = set()\n    todo = [ns[0]]\n    while todo:\n        n = todo.pop()\n        seen.add(n)\n    return len(seen)\n", "identity", "uses an instance as a set member"),
    ("\n\ndef vals(d: dict[str, Node]) -> int:\n    seen = set()\n    for k, n in d.items():\n        seen.add(n)\n    return len(seen)\n", "identity", "uses an instance as a set member"),
    ("\n    def kid(self):\n        return self.nxt\n\n\ndef k(n: Node) -> int:\n    return len({n.kid()})\n", "identity", "uses an instance as a set member"),
    ("\n\ndef f(n: Node = Node(0, None)) -> int:\n    return n.v\n", "module-level instance", "builds an instance of Node at module level"),
    # Review of #167: a special method's port would take the id and the arena, which Mojo's operators cannot.
    ("\n    def __repr__(self) -> str:\n        return 'n'\n", "special method __repr__", "Node.__repr__: a class whose fields hold instances takes no special method but __init__"),
    ("\n    def __eq__(self, other: \"Node\") -> bool:\n        return self.v == other.v\n", "special method __eq__", "takes no special method but __init__"),
])
def test_a_graph_class_changed_or_used_by_identity_is_refused(tmp_path, extra, what, why):
    blocks = _graph_blocks(tmp_path, NODE + extra)
    assert any(f["what"] == what and why in f["why"] and "Node" in f["functions"] for f in blocks), blocks


def test_a_container_field_of_a_graph_class_changed_in_place_is_refused(tmp_path):
    source = ("class Node:\n    def __init__(self, kids: tuple[\"Node\", ...]):\n        self.kids = kids\n        self.tags = []\n\n"
              "    def tag(self, t: str) -> None:\n        self.tags.append(t)\n")
    blocks = _graph_blocks(tmp_path, source)
    assert any(f["what"] == "field tags changed" and "changed in place outside __init__" in f["why"] for f in blocks), blocks


def test_none_against_an_instance_and_keys_of_a_class_with_its_own_eq_and_hash_are_accepted(tmp_path):
    source = (NODE + "\n    def __eq__(self, other: \"Node\") -> bool:\n        return self.v == other.v\n\n"
              "    def __hash__(self) -> int:\n        return self.v\n\n"
              "    def last(self) -> bool:\n        return self.nxt is None\n\n\n"
              "def count(n: Node) -> int:\n    return len({n})\n")
    blocks = _graph_blocks(tmp_path, source)
    # Their special methods are refused (review of #167), but neither keys nor `is None` is identity.
    assert {f["what"] for f in blocks if "Node" in f["functions"]} <= {"fields holding instances", "record", "special method __eq__",
                                                                       "special method __hash__"}, blocks


def test_a_field_holding_an_instance_or_another_value_is_refused(tmp_path):
    source = ("class Node:\n    def __init__(self, nxt: \"Node\", flag: bool):\n        if flag:\n            self.nxt = nxt\n"
              "        else:\n            self.nxt = 0\n")
    blocks = _graph_blocks(tmp_path, source)
    assert any("holds an instance of a class and, elsewhere, another value than None" in f["why"] for f in blocks), blocks


def test_a_field_given_an_instance_only_in_a_method_makes_a_graph_class(tmp_path):
    """Review of #161: `held` reads every method, so the class is a graph class and the change is
    refused, as on main a field holding an instance was."""
    source = ("class Leaf:\n    def __init__(self, v: int):\n        self.v = v\n\n\n"
              "class H:\n    def __init__(self, v: int):\n        self.n = None\n\n"
              "    def grow(self, v: int) -> None:\n        self.n = Leaf(v)\n")
    blocks = _graph_blocks(tmp_path, source)
    assert any(f["what"] == "field n changed" and "H" in f["functions"] for f in blocks), blocks


def test_a_parameter_used_in_a_scalar_field_makes_no_graph_class(tmp_path):
    source = ("class Leaf:\n    def __init__(self, v: int):\n        self.v = v\n\n\n"
              "class Bag:\n    def __init__(self, ns: list[Leaf]):\n        self.count = len(ns)\n")
    blocks = _graph_blocks(tmp_path, source)
    assert not [f for f in blocks if f["what"] == "fields holding instances"], blocks


def test_a_field_name_shared_with_another_class_does_not_refuse_a_graph_class(tmp_path):
    source = (NODE + "\n\nclass Other:\n    def __init__(self):\n        self.v = 0\n\n    def bump(self) -> None:\n        self.v += 1\n")
    blocks = _graph_blocks(tmp_path, source)
    assert not [f for f in blocks if f["what"] == "field v changed" and "Node" in f["functions"]], blocks


def test_is_true_and_is_false_are_no_identity_of_a_node(tmp_path):
    blocks = _graph_blocks(tmp_path, NODE + "\n    def flag(self, b: bool) -> bool:\n        return b is True or b is not False\n")
    assert not [f for f in blocks if f["what"] == "identity"], blocks


def test_a_call_known_to_return_a_scalar_holds_no_node_and_a_local_id_is_no_identity(tmp_path):
    source = (NODE + "\n    def size(self) -> int:\n        return 1\n\n\n"
              "def count(n: Node) -> int:\n    return len({n.size(), len([n])})\n\n\n"
              "def first(row: list) -> int:\n    id = row[0]\n    return id\n")
    blocks = _graph_blocks(tmp_path, source)
    assert not [f for f in blocks if f["what"] == "identity"], blocks

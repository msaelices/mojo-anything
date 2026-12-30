import json
import math
import re

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from mojo_anything.cases import (
    CASES_FILE,
    SIDECAR_FILE,
    Case,
    Recording,
    RecordingError,
    UnencodableValue,
    append_fuzz_cases,
    case_line,
    decode_value,
    encode_value,
    exception_type_name,
    read_recording,
    write_recording,
)


def same(a, b):
    """Equal in type and value, recursively, including set members and dict keys.

    NaN equals NaN; -0.0 differs from 0.0.
    """
    if type(a) is not type(b):
        return False
    if isinstance(a, float):
        if math.isnan(a) or math.isnan(b):
            return math.isnan(a) and math.isnan(b)
        return a == b and math.copysign(1, a) == math.copysign(1, b)
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    if isinstance(a, (set, frozenset)):
        return len(a) == len(b) and all(any(same(x, y) for y in b) for x in a)
    if isinstance(a, dict):
        ka, kb = list(a), list(b)
        return len(ka) == len(kb) and all(same(x, y) and same(a[x], b[y]) for x, y in zip(ka, kb))
    return a == b


def through_json(value):
    """Encode, serialize as a case line would, parse, decode."""
    return decode_value(json.loads(json.dumps(encode_value(value), ensure_ascii=False, allow_nan=False)))


# Values ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        False,
        0,
        3,
        3.0,
        -0.0,
        1e16,
        5e-324,
        2**53,
        2**53 + 1,
        -(2**53) - 1,
        2**63,
        -(2**200),
        float("inf"),
        float("-inf"),
        "",
        "héllo 日本 😀",
        "lone \udc80 surrogate",
        b"\x00\xff",
        bytearray(b"ab"),
        (1, "a", (2.0,)),
        (),
        {1, 2, 3},
        {1.0, True, "x", (1,), -0.0},
        frozenset({"a", (1, frozenset({2}))}),
        set(),
        {"a": 1, "b": [1, (2,)]},
        {1: "int key", True: "bool key", (1, 2): "tuple key", 2.0: "float key"},
        {"$int": "not a marker", "": "empty key"},
        {"$tuple": [1], "x": 2},
        [[], {}, ()],
    ],
)
def test_every_marker_round_trips(value):
    assert same(through_json(value), value)


def test_nan_round_trips():
    assert math.isnan(through_json(float("nan")))


def test_int_float_and_bool_stay_distinct_everywhere():
    assert [type(through_json(v)) for v in (3, 3.0, True)] == [int, float, bool]
    assert [type(x) for x in through_json({2: 0, True: 0, 3.0: 0})] == [int, bool, float]
    assert {type(x) for x in through_json({1.0, "a"})} == {float, str}


def test_tuple_and_list_stay_distinct():
    assert type(through_json((1,))) is tuple and type(through_json([1])) is list


def test_big_ints_cross_as_strings():
    assert encode_value(2**53) == 2**53
    assert encode_value(2**53 + 1) == {"$int": str(2**53 + 1)}


def test_float_subclass_is_recorded_as_float():
    class F(float):
        pass

    assert type(through_json(F(1.5))) is float


def test_set_encoding_is_deterministic():
    assert encode_value({"b", "a", "c"}) == encode_value({"c", "a", "b"}) == {"$set": ["a", "b", "c"]}


def test_dict_with_dollar_key_is_not_read_as_marker():
    assert encode_value({"$int": "5"}) == {"$dict": [["$int", "5"]]}


def test_dict_key_order_is_kept():
    assert list(through_json({"b": 1, "a": 2})) == ["b", "a"]
    assert list(through_json({2: "x", 1: "y"})) == [2, 1]


def test_unencodable_value_is_an_error():
    with pytest.raises(UnencodableValue):
        encode_value(object())
    with pytest.raises(UnencodableValue):
        encode_value([lambda: None])


@pytest.mark.parametrize(
    "bad",
    [
        {"$nope": 1},
        {"$float": "1.5"},
        {"$int": "1", "$tuple": []},
        {"$int": 1.9},
        {"$int": " 1_0 "},
        {"$int": True},
        {"$int": "5"},  # small ints are plain numbers
        2**53 + 1,  # big ints are markers
        {"$tuple": {"a": 1}},
        {"$set": "abc"},
        {"$set": [[1]]},
        {"$set": [2, 1]},  # unsorted
        {"$bytes": "ab cd"},
        {"$bytes": "ABCD"},  # hex is lower-case
        {"$str": "abc"},
        {"$str": [97]},  # encodable as a plain string
        {"$dict": [["a", 1]]},  # a plain object would do
        {"$dict": [[1]]},
        {"$dict": "x"},
    ],
)
def test_non_canonical_or_malformed_values_are_refused(bad):
    with pytest.raises(RecordingError):
        decode_value(bad)


json_values = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats()
    | st.text()
    | st.text(st.characters(categories=["Cs", "Ll", "So"]), max_size=5)
    | st.binary(),
    lambda children: st.lists(children, max_size=4)
    | st.tuples(children, children)
    | st.dictionaries(st.text(max_size=5) | st.integers() | st.booleans() | st.floats(allow_nan=False), children, max_size=4)
    | st.sets(st.integers() | st.booleans() | st.floats(allow_nan=False) | st.text(max_size=5), max_size=4)
    | st.frozensets(st.integers() | st.text(max_size=5) | st.tuples(st.integers()), max_size=4),
    max_leaves=20,
)


@settings(max_examples=400)
@given(json_values)
def test_round_trip_property(value):
    assert same(through_json(value), value)


@settings(max_examples=200)
@given(json_values)
def test_encoding_is_canonical(value):
    encoded = encode_value(value)
    assert encode_value(decode_value(encoded)) == encoded


# Cases --------------------------------------------------------------------------------------


def returned(fn, args, value, kwargs=None, **extra):
    kwargs = kwargs or {}
    return Case.returned(fn, args, kwargs, value, args_after=args, kwargs_after=kwargs, **extra)


def test_exception_type_name():
    class ParseError(Exception):
        pass

    assert exception_type_name(ValueError("x")) == "ValueError"
    assert exception_type_name(ParseError()) == f"{__name__}.test_exception_type_name.<locals>.ParseError"


def test_case_records_args_after_and_stdout():
    case = Case.returned("sort_in_place", [[3, 1, 2]], {}, None, args_after=[[1, 2, 3]], kwargs_after={}, stdout="sorted\n")
    back = Case.from_json(json.loads(case_line(case)))
    assert back.args == [[3, 1, 2]] and back.args_after == [[1, 2, 3]]
    assert back.stdout == "sorted\n" and back.outcome() == "ok" and back.ok is None


def test_case_snapshots_arguments_so_later_mutation_cannot_reach_it():
    xs = [3, 1, 2]
    case = Case.returned("sort_in_place", [xs], {}, None, args_after=[xs], kwargs_after={})
    xs.sort()
    assert case.args == [[3, 1, 2]]


def test_args_after_is_required():
    with pytest.raises(TypeError):
        Case.returned("f", [1], {}, 3)


def test_raised_case_keeps_type_and_message():
    data = json.loads(case_line(Case.raised("f", [], {}, ValueError("bad input"), args_after=[], kwargs_after={})))
    assert data["err"] == {"type": "ValueError", "message": "bad input"}
    assert "ok" not in data


def test_returning_none_is_an_ok_outcome():
    assert json.loads(case_line(returned("f", [], None)))["ok"] is None


BASE = {"fn": "f", "args": [], "kwargs": {}, "stdout": "", "args_after": [], "kwargs_after": {}, "src": "generated"}


@pytest.mark.parametrize(
    "data",
    [
        BASE,  # no outcome
        {**BASE, "ok": 1, "err": {"type": "E", "message": ""}},
        {"fn": "f", "args": [], "kwargs": {}, "ok": 1},
        {**BASE, "err": {"message": "no type"}},
        {**BASE, "err": {"type": 5, "message": ""}},
        {**BASE, "err": {"type": "E"}},
        {**BASE, "timeout": False},
        {**BASE, "crash": None},
        {**BASE, "crash": ""},
        {**BASE, "ok": 1, "fn": 5},
        {**BASE, "ok": 1, "args": "ab"},
        {**BASE, "ok": 1, "stdout": None},
        {**BASE, "ok": 1, "src": "bogus"},
        {**BASE, "ok": 1, "kwargs": []},
        {**BASE, "ok": 1, "extra": 1},
        [],
    ],
)
def test_malformed_cases_are_refused(data):
    with pytest.raises(RecordingError):
        Case.from_json(data)


def test_case_without_outcome_cannot_be_written():
    with pytest.raises(RecordingError):
        case_line(Case("f", [], {}, [], {}))


def test_ok_without_has_ok_is_refused():
    with pytest.raises(RecordingError):
        case_line(Case("f", [], {}, [], {}, ok=5, err={"type": "E", "message": ""}))


def test_non_string_kwargs_keys_are_refused():
    with pytest.raises(RecordingError):
        case_line(Case("f", [], {1: 2}, [], {1: 2}, ok=1, has_ok=True))


# Recording on disk ----------------------------------------------------------------------------


def make_recording(**settings_):
    return Recording(
        cases=[
            returned("add", [1, 2], 3),
            Case.raised("add", [1, None], {}, TypeError("nope"), args_after=[1, None], kwargs_after={}),
        ],
        fingerprint={"files": {"m.py": "0" * 64}, "python": "3.13.0"},
        settings={"compare_messages": False, "float_tolerance": None, **settings_},
        unit={"language": "python", "module": "m"},
    )


def edit_sidecar(tmp_path, change):
    path = tmp_path / SIDECAR_FILE
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


def test_recording_round_trips(tmp_path):
    write_recording(tmp_path, make_recording())
    rec = read_recording(tmp_path)
    assert [c.outcome() for c in rec.cases] == ["ok", "err"]
    assert rec.fingerprint["python"] == "3.13.0"
    assert rec.settings == {"compare_messages": False, "float_tolerance": None}
    assert not list(tmp_path.glob(".*.tmp")), "temporary files left behind"


@pytest.mark.parametrize("name", [SIDECAR_FILE, CASES_FILE])
def test_missing_file_fails(tmp_path, name):
    write_recording(tmp_path, make_recording())
    (tmp_path / name).unlink()
    with pytest.raises(RecordingError, match="missing"):
        read_recording(tmp_path)


def test_edited_case_fails(tmp_path):
    write_recording(tmp_path, make_recording())
    path = tmp_path / CASES_FILE
    path.write_text(path.read_text().replace('"ok": 3', '"ok": 4'))
    with pytest.raises(RecordingError, match="changed after recording"):
        read_recording(tmp_path)


def test_removed_case_fails(tmp_path):
    write_recording(tmp_path, make_recording())
    path = tmp_path / CASES_FILE
    path.write_text(path.read_text().splitlines(keepends=True)[0])
    with pytest.raises(RecordingError, match="holds 1 cases"):
        read_recording(tmp_path)


def test_missing_final_newline_fails(tmp_path):
    write_recording(tmp_path, make_recording())
    path = tmp_path / CASES_FILE
    path.write_bytes(path.read_bytes().rstrip(b"\n"))
    with pytest.raises(RecordingError, match="newline"):
        read_recording(tmp_path)


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.pop("fingerprint"),
        lambda d: d.update(fingerprint={}),
        lambda d: d.pop("settings"),
        lambda d: d["settings"].pop("float_tolerance"),
        lambda d: d["settings"].update(compare_messages="yes"),
        lambda d: d.pop("cases"),
        lambda d: d.pop("appended"),
        lambda d: d["cases"].update(count=True),
        lambda d: d["cases"].update(count=-1),
        lambda d: d["cases"].update(count=0),
        lambda d: d.update(schema="mojo-anything/recording@0"),
        lambda d: d.update(unit=[]),
    ],
)
def test_sidecar_without_what_checks_need_fails(tmp_path, change):
    write_recording(tmp_path, make_recording())
    edit_sidecar(tmp_path, change)
    with pytest.raises(RecordingError):
        read_recording(tmp_path)


def test_sidecar_that_is_not_an_object_fails(tmp_path):
    write_recording(tmp_path, make_recording())
    (tmp_path / SIDECAR_FILE).write_text("[]")
    with pytest.raises(RecordingError):
        read_recording(tmp_path)


def test_loosening_a_setting_after_recording_fails(tmp_path):
    write_recording(tmp_path, make_recording())
    edit_sidecar(tmp_path, lambda d: d["settings"].update(float_tolerance=0.5))
    with pytest.raises(RecordingError, match="changed after recording"):
        read_recording(tmp_path)


def test_changing_the_fingerprint_after_recording_fails(tmp_path):
    write_recording(tmp_path, make_recording())
    edit_sidecar(tmp_path, lambda d: d["fingerprint"].update(python="3.14.0"))
    with pytest.raises(RecordingError, match="changed after recording"):
        read_recording(tmp_path)


def test_empty_recording_cannot_be_written(tmp_path):
    with pytest.raises(RecordingError, match="no cases"):
        write_recording(tmp_path, Recording(cases=[], fingerprint={"python": "3"}))


def test_fuzz_cases_can_be_appended_and_are_hashed(tmp_path):
    write_recording(tmp_path, make_recording())
    append_fuzz_cases(tmp_path, [returned("add", [5, 5], 10, src="fuzz")])
    assert len(read_recording(tmp_path).cases) == 3
    path = tmp_path / CASES_FILE
    path.write_text(path.read_text().replace('"ok": 10', '"ok": 11'))
    with pytest.raises(RecordingError, match="appended by fuzz"):
        read_recording(tmp_path)


def test_unaccounted_appended_line_fails(tmp_path):
    write_recording(tmp_path, make_recording())
    with (tmp_path / CASES_FILE).open("a") as f:
        f.write(case_line(returned("add", [5, 5], 10, src="fuzz")) + "\n")
    with pytest.raises(RecordingError, match="accounts for 2"):
        read_recording(tmp_path)


def test_only_fuzz_cases_can_be_appended(tmp_path):
    write_recording(tmp_path, make_recording())
    with pytest.raises(RecordingError, match="only cases from fuzz"):
        append_fuzz_cases(tmp_path, [returned("add", [6, 6], 12)])


def test_same_call_with_different_outcomes_fails(tmp_path):
    write_recording(tmp_path, make_recording())
    with pytest.raises(RecordingError, match="different outcome"):
        append_fuzz_cases(tmp_path, [returned("add", [1, 2], 4, src="fuzz")])


def test_same_call_recorded_twice_with_same_outcome_is_fine(tmp_path):
    rec = make_recording()
    rec.cases.append(returned("add", [1, 2], 3, src="tests"))
    write_recording(tmp_path, rec)
    assert len(read_recording(tmp_path).cases) == 3


def test_malformed_line_is_a_recording_error_with_its_line(tmp_path):
    write_recording(tmp_path, make_recording())
    path = tmp_path / CASES_FILE
    lines = path.read_text().splitlines(keepends=True)
    path.write_text(lines[0] + "[]\n")
    edit_sidecar(tmp_path, lambda d: None)  # sidecar unchanged
    with pytest.raises(RecordingError):
        read_recording(tmp_path)


def test_conflicting_fuzz_case_leaves_the_recording_untouched(tmp_path):
    write_recording(tmp_path, make_recording())
    before = {name: (tmp_path / name).read_bytes() for name in (CASES_FILE, SIDECAR_FILE)}
    with pytest.raises(RecordingError, match="different outcome"):
        append_fuzz_cases(tmp_path, [returned("add", [1, 2], 4, src="fuzz")])
    assert {name: (tmp_path / name).read_bytes() for name in before} == before
    assert len(read_recording(tmp_path).cases) == 2
    assert not list(tmp_path.glob("*.bak"))


def test_error_messages_do_not_count_as_nondeterminism_unless_compared(tmp_path):
    def rec(compare_messages):
        r = make_recording(compare_messages=compare_messages)
        r.cases.append(Case.raised("add", [1, None], {}, TypeError("other text"), args_after=[1, None], kwargs_after={}, src="tests"))
        return r

    write_recording(tmp_path, rec(False))
    assert len(read_recording(tmp_path).cases) == 3
    other = tmp_path / "compared"
    other.mkdir()
    with pytest.raises(RecordingError, match="different outcome"):
        write_recording(other, rec(True))


def test_non_bool_has_ok_is_refused():
    with pytest.raises(RecordingError):
        case_line(Case("f", [], {}, [], {}, ok=1, has_ok=1))


ODD_VALUES = ["NaN", "1e400", "[" * 5000 + "]" * 5000]


@pytest.mark.parametrize("value", ODD_VALUES)
def test_odd_json_values_are_recording_errors(tmp_path, value):
    """Reached only with a forged sidecar, so forge one with matching hashes."""
    from mojo_anything.cases import _sidecar, _sidecar_bytes

    rec = make_recording()
    line = case_line(rec.cases[0]).replace('"ok": 3', f'"ok": {value}')
    body = (line + "\n").encode()
    (tmp_path / CASES_FILE).write_bytes(body)
    (tmp_path / SIDECAR_FILE).write_bytes(_sidecar_bytes(_sidecar(rec.unit, rec.fingerprint, rec.settings, body, b"")))
    with pytest.raises(RecordingError, match="cases.jsonl:1"):
        read_recording(tmp_path)


# ---------------------------------------------------------------------------------------------
# recording@2: calls on instances of ported classes (docs/classes.md)
# ---------------------------------------------------------------------------------------------

from mojo_anything.cases import SCHEMA, SCHEMA_CLASSES, SELF, Obj  # noqa: E402

STACK = {"Stack": {"qualname": "m.Stack", "fields": ["items"]}}


def _stack_cases():
    return [
        Case("Stack.__init__", [], {}, [], {}, ok=None, has_ok=True, self_after={"items": []}),
        Case("Stack.push", [4], {}, [4], {}, ok=None, has_ok=True, self_={"items": []}, self_after={"items": [4]}),
        Case("Stack.push", [4], {}, [4], {}, ok=None, has_ok=True, self_={"items": [4]}, self_after={"items": [4, 4]}),
        Case("Stack.pop", [], {}, [], {}, ok=4, has_ok=True, self_={"items": [4]}, self_after={"items": []}),
        Case("Stack.pop", [], {}, [], {}, err={"type": "IndexError", "message": "pop from empty list"},
             self_={"items": []}, self_after={"items": []}),
        Case("Stack.chain", [], {}, [], {}, ok=SELF, has_ok=True, self_={"items": []}, self_after={"items": []}),
    ]


def _class_recording(cases=None, classes=STACK):
    return Recording(cases=cases or _stack_cases(), fingerprint={"python": "3.13.0"}, unit={"module": "m", "classes": classes})


def test_new_values_round_trip_exactly():
    for value in (NotImplemented, SELF, Obj.of("m.Point", {"x": 1, "y": [2.0, None]}), [Obj.of("m.P", {})]):
        assert decode_value(encode_value(value)) == value
    assert encode_value(Obj.of("m.Point", {"x": 1})) == {"$obj": ["m.Point", {"x": 1}]}
    for bad in ({"$obj": ["m.P"]}, {"$obj": [1, {}]}, {"$self": 1}, {"$NotImplemented": False}):
        with pytest.raises(RecordingError):
            decode_value(bad)


def test_a_recording_with_classes_is_recording_2_and_reads_back(tmp_path):
    write_recording(tmp_path, _class_recording())
    assert json.loads((tmp_path / SIDECAR_FILE).read_text())["schema"] == SCHEMA_CLASSES
    rec = read_recording(tmp_path)
    assert rec.cases[3].self_ == {"items": [4]} and rec.cases[3].self_after == {"items": []} and rec.cases[5].ok is SELF


def test_a_recording_with_a_hierarchy_is_recording_3_and_reads_back(tmp_path):
    from mojo_anything.cases import SCHEMA_HIERARCHIES

    classes = {"Expr": {"qualname": "m.Expr", "fields": ["line"], "base": None}, "Lit": {"qualname": "m.Lit", "fields": ["line", "v"], "base": "Expr"}}
    cases = [Case("Lit.__init__", [1, 2], {}, [1, 2], {}, ok=None, has_ok=True, self_after={"line": 1, "v": 2})]
    write_recording(tmp_path, _class_recording(cases=cases, classes=classes))
    assert json.loads((tmp_path / SIDECAR_FILE).read_text())["schema"] == SCHEMA_HIERARCHIES
    assert read_recording(tmp_path).unit["classes"]["Lit"]["base"] == "Expr"


def test_a_recording_of_functions_stays_recording_1_byte_for_byte(tmp_path):
    write_recording(tmp_path, Recording(cases=[Case("f", [1], {}, [1], {}, ok=2, has_ok=True)], fingerprint={"python": "3"}))
    sidecar = json.loads((tmp_path / SIDECAR_FILE).read_text())
    assert sidecar["schema"] == SCHEMA and "self" not in (tmp_path / CASES_FILE).read_text()


def test_the_same_method_on_two_states_is_two_calls(tmp_path):
    # push(4) on [] and on [4]: different outcomes, and not a nondeterministic original.
    write_recording(tmp_path, _class_recording())
    assert len(read_recording(tmp_path).cases) == 6


@pytest.mark.parametrize(("case", "says"), [
    (Case("Stack.push", [1], {}, [1], {}, ok=None, has_ok=True, self_after={"items": [1]}), "needs `self` and `self_after`"),
    (Case("Stack.__init__", [], {}, [], {}, ok=None, has_ok=True, self_={"items": []}, self_after={"items": []}), "no `self` before"),
    (Case("Stack.__init__", [], {}, [], {}, err={"type": "E", "message": ""}, self_after={"items": []}), "exactly when it returned"),
    (Case("Stack.pop", [], {}, [], {}, timeout=True, self_={"items": [1]}, self_after={"items": []}), "repeats `self`"),
    (Case("f", [], {}, [], {}, ok=1, has_ok=True, self_={"items": []}, self_after={"items": []}), "not to the function"),
])
def test_where_self_goes_is_checked(case, says):
    with pytest.raises(RecordingError, match=says):
        case.to_json()


@pytest.mark.parametrize(("case", "says"), [
    (Case("Queue.put", [1], {}, [1], {}, ok=None, has_ok=True, self_={"q": []}, self_after={"q": [1]}), "does not port"),
    (Case("Stack.push", [1], {}, [1], {}, ok=None, has_ok=True, self_={"stuff": []}, self_after={"stuff": [1]}), "the class has"),
    (Case("f", [Obj.of("m.Stack", {"other": 1})], {}, [Obj.of("m.Stack", {"other": 1})], {}, ok=1, has_ok=True), "not a ported class"),
    (Case("f", [], {}, [], {}, ok=SELF, has_ok=True), "never of a function or a constructor"),
])
def test_states_must_match_the_class_table(tmp_path, case, says):
    with pytest.raises(RecordingError, match=says):
        write_recording(tmp_path, _class_recording(cases=_stack_cases() + [case]))


def test_a_class_table_is_covered_by_the_hash(tmp_path):
    write_recording(tmp_path, _class_recording())
    path = tmp_path / SIDECAR_FILE
    sidecar = json.loads(path.read_text())
    sidecar["unit"]["classes"]["Stack"]["fields"] = ["items", "extra"]
    path.write_text(json.dumps(sidecar))
    with pytest.raises(RecordingError):
        read_recording(tmp_path)


def test_a_schema_that_does_not_match_the_unit_is_refused(tmp_path):
    write_recording(tmp_path, _class_recording())
    path = tmp_path / SIDECAR_FILE
    sidecar = json.loads(path.read_text())
    sidecar["schema"] = SCHEMA
    path.write_text(json.dumps(sidecar))
    with pytest.raises(RecordingError, match="expected 'mojo-anything/recording@2'"):
        read_recording(tmp_path)


def test_states_are_copied_when_a_case_is_built():
    items = []
    state = {"items": items}
    case = Case.returned("Stack.push", [4], {}, None, args_after=[4], kwargs_after={}, self_=state, self_after=state)
    items.append(4)
    assert case.self_ == {"items": []} and case.self_after is not case.self_


@pytest.mark.parametrize(("case", "says"), [
    (Case("Stack.push", [1], {}, [1], {}, ok=None, has_ok=True, self_={"items": [SELF]}, self_after={"items": []}), "only the whole result"),
    (Case("Stack.push", [SELF], {}, [SELF], {}, ok=None, has_ok=True, self_={"items": []}, self_after={"items": []}), "only the whole result"),
    (Case("Stack.chain", [], {}, [], {}, ok=[SELF], has_ok=True, self_={"items": []}, self_after={"items": []}), "only the whole result"),
    (Case("Stack.__init__", [], {}, [], {}, ok=SELF, has_ok=True, self_after={"items": []}), "never of a function or a constructor"),
    (Case("Stack.__init__", [], {}, [], {}, ok=1, has_ok=True, self_after={"items": []}), "returns None"),
    (Case("Stack.push", [1], {}, [1], {}, ok=None, has_ok=True, self_={"items": [Obj.of("m.Stack", {"items": []})]},
          self_after={"items": []}), "fields cannot"),
])
def test_self_and_instances_go_only_where_they_can(tmp_path, case, says):
    with pytest.raises(RecordingError, match=says):
        write_recording(tmp_path, _class_recording(cases=_stack_cases() + [case]))


def test_a_timed_out_state_with_nan_repeats_itself():
    nan = float("nan")
    Case("Stack.pop", [], {}, [], {}, timeout=True, self_={"items": [nan]}, self_after={"items": [nan]}).to_json()
    with pytest.raises(RecordingError, match="repeats"):
        Case("Stack.pop", [], {}, [], {}, timeout=True, self_={"items": [0.0]}, self_after={"items": [-0.0]}).to_json()


def test_instances_compare_by_their_encoding_and_stay_out_of_sets():
    assert Obj.of("m.P", {"x": 1}) != Obj.of("m.P", {"x": True})
    assert Obj.of("m.P", {"x": float("nan")}) == decode_value(encode_value(Obj.of("m.P", {"x": float("nan")})))
    for value in ({Obj.of("m.P", {"x": 1})}, {Obj.of("m.P", {"x": 1}): 1}):
        with pytest.raises(UnencodableValue):
            encode_value(value)


@pytest.mark.parametrize("classes", [
    {"Stack": {"qualname": "m.Other", "fields": []}},
    {"Stack": {"qualname": "!! ..", "fields": []}},
    {"A": {"qualname": "m.X.A", "fields": []}, "B": {"qualname": "m.X.A", "fields": []}},
    # recording@3 (docs/hierarchies.md): every class names its base, a class of the table, no cycle.
    {"A": {"qualname": "m.A", "fields": [], "base": None}, "B": {"qualname": "m.B", "fields": []}},
    {"A": {"qualname": "m.A", "fields": [], "base": "Z"}},
    {"A": {"qualname": "m.A", "fields": [], "base": "B"}, "B": {"qualname": "m.B", "fields": [], "base": "A"}},
    {"A": {"qualname": "m.A", "fields": [], "base": "A"}},
])
def test_a_malformed_class_table_is_refused(tmp_path, classes):
    with pytest.raises(RecordingError, match="unit.classes"):
        write_recording(tmp_path, _class_recording(cases=[Case("f", [], {}, [], {}, ok=1, has_ok=True)], classes=classes))


def test_a_method_name_must_be_an_identifier():
    with pytest.raises(RecordingError, match="neither a function"):
        Case("Stack.<bad>", [], {}, [], {}, ok=1, has_ok=True, self_={}, self_after={}).to_json()


def test_not_implemented_needs_a_recording_with_classes(tmp_path):
    with pytest.raises(RecordingError, match="recording@2"):
        write_recording(tmp_path, Recording(cases=[Case("f", [], {}, [], {}, ok=NotImplemented, has_ok=True)], fingerprint={"python": "3"}))


# ---------------------------------------------------------------------------------------------
# recording@4: fields holding instances, numbered per case (docs/hierarchies.md, part 2)
# ---------------------------------------------------------------------------------------------

from mojo_anything.cases import SCHEMA_GRAPHS, _call_key, case_line, numbered  # noqa: E402

TREE = {
    "Expr": {"qualname": "m.Expr", "fields": [], "base": None, "nodes": []},
    "Lit": {"qualname": "m.Lit", "fields": ["v"], "base": "Expr", "nodes": []},
    "Add": {"qualname": "m.Add", "fields": ["a", "b"], "base": "Expr", "nodes": ["a", "b"]},
}


def _shared_add():
    """`Add(n, n)`: one Lit held twice."""
    n = Obj.of("m.Lit", {"v": 1})
    return n, Case("Add.__init__", [n, n], {}, [n, n], {}, ok=None, has_ok=True, self_after={"a": n, "b": n}, numbered=True)


def test_sharing_is_numbered_in_walk_order_and_reads_back(tmp_path):
    n, case = _shared_add()
    line = json.loads(case_line(case))
    assert line["args"] == [{"$obj": ["m.Lit", {"v": 1}, 0]}, {"$ref": 0}]
    assert line["args_after"] == [{"$ref": 0}, {"$ref": 0}] and line["self_after"] == {"a": {"$ref": 0}, "b": {"$ref": 0}}
    write_recording(tmp_path, Recording(cases=[case], fingerprint={"python": "3"}, unit={"module": "m", "classes": TREE}))
    assert json.loads((tmp_path / SIDECAR_FILE).read_text())["schema"] == SCHEMA_GRAPHS
    back = read_recording(tmp_path).cases[0]
    assert back.numbered and back.args[0] is back.args[1] is back.self_after["a"] is back.self_after["b"]


def test_equal_copies_and_one_shared_node_encode_apart():
    shared = _shared_add()[1]
    a, b = Obj.of("m.Lit", {"v": 1}), Obj.of("m.Lit", {"v": 1})
    copies = Case("Add.__init__", [a, b], {}, [a, b], {}, ok=None, has_ok=True, self_after={"a": a, "b": b}, numbered=True)
    assert case_line(shared) != case_line(copies)
    assert json.loads(case_line(copies))["args"][1] == {"$obj": ["m.Lit", {"v": 1}, 1]}
    with numbered():
        assert Obj.of("m.Add", {"a": a, "a2": a}) != Obj.of("m.Add", {"a": a, "a2": b})  # sharing inside counts


def test_self_is_walked_first_and_a_node_of_it_returned_is_a_ref():
    n = Obj.of("m.Lit", {"v": 1})
    case = Case("Add.left", [], {}, [], {}, ok=n, has_ok=True, self_={"a": n, "b": n}, self_after={"a": n, "b": n}, numbered=True)
    line = json.loads(case_line(case))
    assert line["self"] == {"a": {"$obj": ["m.Lit", {"v": 1}, 0]}, "b": {"$ref": 0}} and line["ok"] == {"$ref": 0}
    back = Case.from_json(line, numbered=True)  # decoded whole: the result is self's node itself
    assert back.ok is back.self_["a"] is back.self_after["b"]


@pytest.mark.parametrize(("case", "says"), [
    # $self only where an instance may be: never in a field outside `nodes`, a set or a dict key.
    (lambda n: Case("Lit.f", [], {}, [], {}, ok=Obj.of("m.Lit", {"v": SELF}), has_ok=True, self_={"v": 1}, self_after={"v": 1}, numbered=True), "`$self`"),
    (lambda n: Case("Lit.f", [], {}, [], {}, ok=frozenset({SELF, 1}), has_ok=True, self_={"v": 1}, self_after={"v": 1}, numbered=True), "`$self`"),
    (lambda n: Case("Lit.f", [], {}, [], {}, ok={SELF: 1}, has_ok=True, self_={"v": 1}, self_after={"v": 1}, numbered=True), "`$self`"),
    (lambda n: Case("Lit.__init__", [SELF], {}, [SELF], {}, ok=None, has_ok=True, self_after={"v": 1}, numbered=True), "`$self`"),
    (lambda n: Case("Lit.f", [], {}, [], {}, ok=None, has_ok=True, self_={"v": SELF}, self_after={"v": 1}, numbered=True), "`$self`"),
    # In a `nodes` field of self's own state, before or after: a cycle through self.
    (lambda n: Case("Add.f", [], {}, [], {}, ok=None, has_ok=True, self_={"a": SELF, "b": None}, self_after={"a": None, "b": None}, numbered=True), "`$self`"),
    (lambda n: Case("Add.f", [], {}, [], {}, ok=None, has_ok=True, self_={"a": None, "b": None}, self_after={"a": (SELF,), "b": None}, numbered=True), "`$self`"),
])
def test_self_is_refused_where_no_instance_may_be(tmp_path, case, says):
    with pytest.raises((RecordingError, UnencodableValue), match=re.escape(says) + "|set or a dict key"):
        write_recording(tmp_path, Recording(cases=[case(None)], fingerprint={"python": "3"}, unit={"module": "m", "classes": TREE}))


def test_self_given_to_its_own_method_or_put_in_an_argument_is_recorded(tmp_path):
    """`n.combine(n)` and `lst.append(self)`: `self` is `$self` in the arguments too, so a port
    that copies it differs."""
    n = Obj.of("m.Lit", {"v": 1})
    cases = [Case("Add.combine", [SELF], {}, [SELF], {}, ok=None, has_ok=True, self_={"a": n, "b": n}, self_after={"a": n, "b": n}, numbered=True),
             Case("Add.keep", [[]], {}, [[SELF]], {}, ok=None, has_ok=True, self_={"a": n, "b": n}, self_after={"a": n, "b": n}, numbered=True)]
    write_recording(tmp_path, Recording(cases=cases, fingerprint={"python": "3"}, unit={"module": "m", "classes": TREE}))
    back = read_recording(tmp_path).cases
    assert back[0].args == [SELF] and back[1].args_after == [[SELF]]


def test_a_fresh_case_has_the_key_of_the_recorded_one(tmp_path):
    """fuzz, gate and diff match fresh cases against recorded ones by key; a case with no
    outcome yet (diff's probe) has one too."""
    write_recording(tmp_path, Recording(cases=[_shared_add()[1]], fingerprint={"python": "3"}, unit={"module": "m", "classes": TREE}))
    recorded = read_recording(tmp_path).cases[0]
    n = Obj.of("m.Lit", {"v": 1})
    probe = Case("Add.__init__", [n, n], {}, [], {})
    assert _call_key(probe, numbered=True) == _call_key(recorded)
    assert _call_key(Case("Add.__init__", [n, Obj.of("m.Lit", {"v": 1})], {}, [], {}), numbered=True) != _call_key(recorded)


def test_self_inside_a_result_is_allowed_in_recording_4_only(tmp_path):
    n = Obj.of("m.Lit", {"v": 1})
    built = Obj.of("m.Add", {"a": SELF, "b": n})
    case = Case("Add.wrap", [n], {}, [n], {}, ok=built, has_ok=True, self_={"a": n, "b": n}, self_after={"a": n, "b": n}, numbered=True)
    write_recording(tmp_path, Recording(cases=[case], fingerprint={"python": "3"}, unit={"module": "m", "classes": TREE}))
    assert read_recording(tmp_path).cases[0].ok.state()["a"] is SELF


@pytest.mark.parametrize(("line", "says"), [
    ({"$obj": ["m.Lit", {"v": 1}, 1]}, "numbers count from 0 in walk order"),
    ({"$obj": ["m.Lit", {"v": 1}]}, "needs [qualified class name, {fields}, number]"),
    ({"$obj": ["m.Lit", {"v": 1}, True]}, "needs [qualified class name, {fields}, number]"),
    ({"$ref": 0}, "names no instance met before it"),
    ({"$obj": ["m.Add", {"a": {"$ref": 0}, "b": None}, 0]}, "a cycle"),
    ({"$set": [{"$obj": ["m.Lit", {"v": 1}, 0]}]}, "inside a set"),
    ({"$tuple": [{"$obj": ["m.Lit", {"v": 1}, 0]}, {"$obj": ["m.Lit", {"v": 1}, 1]}]}, None),  # fine: two nodes
])
def test_a_numbered_value_is_checked(line, says):
    with numbered():
        if says is None:
            decode_value(line)
            return
        with pytest.raises(RecordingError, match=re.escape(says)):
            decode_value(line)


def test_a_ref_is_refused_outside_recording_4():
    with pytest.raises(RecordingError, match="belongs to recording@4"):
        decode_value({"$ref": 0})


def test_an_instance_in_a_field_not_listed_in_nodes_is_refused(tmp_path):
    n = Obj.of("m.Lit", {"v": Obj.of("m.Lit", {"v": 1})})
    case = Case("Lit.__init__", [1], {}, [1], {}, ok=None, has_ok=True, self_after={"v": n}, numbered=True)
    with pytest.raises(RecordingError, match="only a field the class lists in `nodes`"):
        write_recording(tmp_path, Recording(cases=[case], fingerprint={"python": "3"}, unit={"module": "m", "classes": TREE}))


@pytest.mark.parametrize("nodes", [["zz"], "a", ["a", "a"], ["b", "a"]])
def test_nodes_must_list_distinct_fields(tmp_path, nodes):
    classes = {**TREE, "Add": {**TREE["Add"], "nodes": nodes}}
    with pytest.raises(RecordingError, match="nodes"):
        write_recording(tmp_path, Recording(cases=[_shared_add()[1]], fingerprint={"python": "3"}, unit={"module": "m", "classes": classes}))


def test_the_call_key_of_a_numbered_case_is_its_walk(tmp_path):
    """The same call twice with one outcome reads back; the key holds the sharing."""
    write_recording(tmp_path, Recording(cases=[_shared_add()[1], _shared_add()[1]], fingerprint={"python": "3"}, unit={"module": "m", "classes": TREE}))
    assert len(read_recording(tmp_path).cases) == 2


def test_an_instance_in_a_tuple_in_a_set_still_reads_in_recording_2(tmp_path):
    """Review of #162: the set rule of recording@4 leaves @2 and @3 as they were."""
    lit = Obj.of("m.Stack", {"items": []})
    cases = [Case("f", [frozenset({(lit,)})], {}, [frozenset({(lit,)})], {}, ok={(lit,): 1}, has_ok=True)]
    write_recording(tmp_path, _class_recording(cases=cases))
    assert len(read_recording(tmp_path).cases) == 1

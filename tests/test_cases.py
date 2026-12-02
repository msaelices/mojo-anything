import json
import math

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
    case_line,
    decode_value,
    encode_value,
    exception_type_name,
    read_recording,
    write_recording,
)


def same(a, b):
    """Equal in type and value, recursively; NaN equals NaN and -0.0 differs from 0.0."""
    if type(a) is not type(b):
        return False
    if isinstance(a, float):
        if math.isnan(a) or math.isnan(b):
            return math.isnan(a) and math.isnan(b)
        return a == b and math.copysign(1, a) == math.copysign(1, b)
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return list(a) == list(b) and all(same(a[k], b[k]) for k in a)
    return a == b


def through_json(value):
    """Encode, serialize as a case line would, parse, decode."""
    return decode_value(json.loads(json.dumps(encode_value(value), ensure_ascii=False, allow_nan=False)))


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
        2**53,
        2**53 + 1,
        -(2**53) - 1,
        2**63,
        -(2**200),
        float("inf"),
        float("-inf"),
        "",
        "héllo 日本",
        "lone \udc80 surrogate",
        b"\x00\xff",
        bytearray(b"ab"),
        (1, "a", (2.0,)),
        (),
        {1, 2, 3},
        frozenset({"a"}),
        set(),
        {"a": 1, "b": [1, (2,)]},
        {1: "int key", (1, 2): "tuple key"},
        {"$int": "not a marker"},
        {"$tuple": [1], "x": 2},
        [[], {}, ()],
    ],
)
def test_every_marker_round_trips(value):
    assert same(through_json(value), value)


def test_nan_round_trips():
    assert math.isnan(through_json(float("nan")))


def test_int_float_and_bool_stay_distinct():
    assert [type(through_json(v)) for v in (3, 3.0, True)] == [int, float, bool]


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


@pytest.mark.parametrize("bad", [{"$nope": 1}, {"$float": "1.5"}, {"$int": "1", "$tuple": []}])
def test_malformed_markers_are_refused(bad):
    with pytest.raises(RecordingError):
        decode_value(bad)


json_values = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats()
    | st.text()
    | st.binary(),
    lambda children: st.lists(children, max_size=4)
    | st.tuples(children, children)
    | st.dictionaries(st.text(max_size=5) | st.integers(), children, max_size=4)
    | st.frozensets(st.integers() | st.text(max_size=5), max_size=4),
    max_leaves=20,
)


@settings(max_examples=300)
@given(json_values)
def test_round_trip_property(value):
    assert same(through_json(value), value)


# Cases --------------------------------------------------------------------------------------


def test_exception_type_name():
    class ParseError(Exception):
        pass

    assert exception_type_name(ValueError("x")) == "ValueError"
    assert exception_type_name(ParseError()) == f"{__name__}.test_exception_type_name.<locals>.ParseError"


def test_case_records_args_after_and_stdout():
    xs = [3, 1, 2]
    case = Case.returned("sort_in_place", [list(xs)], {}, None, args_after=[sorted(xs)], stdout="sorted\n")
    back = Case.from_json(json.loads(case_line(case)))
    assert back.args == [[3, 1, 2]] and back.args_after == [[1, 2, 3]]
    assert back.stdout == "sorted\n" and back.outcome() == "ok" and back.ok is None


def test_args_after_defaults_to_args():
    data = json.loads(case_line(Case.returned("f", [1], {"k": (2,)}, 3)))
    assert data["args_after"] == [1] and data["kwargs_after"] == {"k": {"$tuple": [2]}}


def test_raised_case_keeps_type_and_message():
    data = json.loads(case_line(Case.raised("f", [], {}, ValueError("bad input"))))
    assert data["err"] == {"type": "ValueError", "message": "bad input"}
    assert "ok" not in data


def test_returning_none_is_an_ok_outcome():
    assert json.loads(case_line(Case.returned("f", [], {}, None)))["ok"] is None


@pytest.mark.parametrize(
    "data",
    [
        {"fn": "f", "args": [], "kwargs": {}, "stdout": "", "args_after": [], "kwargs_after": {}, "src": "generated"},
        {"fn": "f", "args": [], "kwargs": {}, "ok": 1, "err": {"type": "E"}, "stdout": "", "args_after": [], "kwargs_after": {}, "src": "generated"},
        {"fn": "f", "args": [], "kwargs": {}, "ok": 1},
        {"fn": "f", "args": [], "kwargs": {}, "err": {"message": "no type"}, "stdout": "", "args_after": [], "kwargs_after": {}, "src": "generated"},
    ],
)
def test_malformed_cases_are_refused(data):
    with pytest.raises(RecordingError):
        Case.from_json(data)


def test_case_without_outcome_cannot_be_written():
    with pytest.raises(RecordingError):
        case_line(Case("f", []))


# Recording on disk ----------------------------------------------------------------------------


def make_recording():
    return Recording(
        cases=[Case.returned("add", [1, 2], {}, 3), Case.raised("add", [1, None], {}, TypeError("nope"))],
        fingerprint={"files": {"m.py": "0" * 64}, "python": "3.13.0"},
        unit={"language": "python", "module": "m"},
    )


def test_recording_round_trips(tmp_path):
    write_recording(tmp_path, make_recording())
    rec = read_recording(tmp_path)
    assert [c.outcome() for c in rec.cases] == ["ok", "err"]
    assert rec.fingerprint["python"] == "3.13.0"
    assert rec.settings == {"compare_messages": False, "float_tolerance": None}
    assert not list(tmp_path.glob(".*.tmp")), "temporary files left behind"


def test_missing_sidecar_fails(tmp_path):
    write_recording(tmp_path, make_recording())
    (tmp_path / SIDECAR_FILE).unlink()
    with pytest.raises(RecordingError, match="missing"):
        read_recording(tmp_path)


def test_missing_cases_fails(tmp_path):
    write_recording(tmp_path, make_recording())
    (tmp_path / CASES_FILE).unlink()
    with pytest.raises(RecordingError, match="missing"):
        read_recording(tmp_path)


def test_edited_case_fails(tmp_path):
    write_recording(tmp_path, make_recording())
    path = tmp_path / CASES_FILE
    path.write_text(path.read_text().replace('"ok": 3', '"ok": 4'))
    with pytest.raises(RecordingError, match="edited"):
        read_recording(tmp_path)


def test_removed_case_fails(tmp_path):
    write_recording(tmp_path, make_recording())
    path = tmp_path / CASES_FILE
    path.write_text(path.read_text().splitlines(keepends=True)[0])
    with pytest.raises(RecordingError, match="holds 1 cases, 2 were recorded"):
        read_recording(tmp_path)


def test_appended_fuzz_case_is_allowed_other_appends_are_not(tmp_path):
    write_recording(tmp_path, make_recording())
    path = tmp_path / CASES_FILE
    with path.open("a") as f:
        f.write(case_line(Case.returned("add", [5, 5], {}, 10, src="fuzz")) + "\n")
    assert len(read_recording(tmp_path).cases) == 3
    with path.open("a") as f:
        f.write(case_line(Case.returned("add", [6, 6], {}, 12)) + "\n")
    with pytest.raises(RecordingError, match="not from fuzz"):
        read_recording(tmp_path)


def test_empty_recording_fails(tmp_path):
    write_recording(tmp_path, Recording(cases=[], fingerprint={}))
    with pytest.raises(RecordingError, match="no cases"):
        read_recording(tmp_path)


def test_other_schema_fails(tmp_path):
    write_recording(tmp_path, make_recording())
    path = tmp_path / SIDECAR_FILE
    path.write_text(path.read_text().replace("recording@1", "recording@0"))
    with pytest.raises(RecordingError, match="schema"):
        read_recording(tmp_path)


def test_sidecar_without_counts_fails(tmp_path):
    write_recording(tmp_path, make_recording())
    path = tmp_path / SIDECAR_FILE
    data = json.loads(path.read_text())
    del data["cases"]
    path.write_text(json.dumps(data))
    with pytest.raises(RecordingError, match="how many"):
        read_recording(tmp_path)

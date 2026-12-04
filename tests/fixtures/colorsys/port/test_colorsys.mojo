# The port's own tests: values from CPython 3.13's colorsys, and the cases where a result is
# an int because the original returns an argument, or computes on ints.
from std.python import PythonObject
from std.testing import TestSuite, assert_equal, assert_true

from port import (
    hls_to_rgb,
    hsv_to_rgb,
    rgb_to_hls,
    rgb_to_hsv,
    rgb_to_yiq,
    yiq_to_rgb,
)


def _floats(
    t: Tuple[PythonObject, PythonObject, PythonObject]
) raises -> Tuple[Float64, Float64, Float64]:
    return (Float64(py=t[0]), Float64(py=t[1]), Float64(py=t[2]))


def _is_int(x: PythonObject) -> Bool:
    try:
        _ = x.bit_length
        return True
    except:
        return False


def test_yiq_round_trip_values() raises:
    var yiq = _floats(rgb_to_yiq(0.2, 0.4, 0.4))
    assert_equal(yiq[0], 0.33999999999999997)
    assert_equal(yiq[1], -0.11979999999999999)
    assert_equal(yiq[2], -0.04259999999999996)
    var rgb = _floats(yiq_to_rgb(0.5, 0.1, -0.1))
    assert_equal(rgb[0], 0.5323325635103926)
    assert_equal(rgb[1], 0.5360903432888402)
    assert_equal(rgb[2], 0.2182448036951501)


def test_hls_values() raises:
    var hls = _floats(rgb_to_hls(0.2, 0.4, 0.4))
    assert_equal(hls[0], 0.5)
    assert_equal(hls[1], 0.30000000000000004)
    assert_equal(hls[2], 0.3333333333333333)
    var rgb = _floats(hls_to_rgb(0.5, 0.3, 0.5))
    assert_equal(rgb[0], 0.15000000000000002)
    assert_equal(rgb[1], 0.44999999999999984)
    assert_equal(rgb[2], 0.44999999999999996)


def test_hsv_values() raises:
    var hsv = _floats(rgb_to_hsv(0.2, 0.4, 0.4))
    assert_equal(hsv[0], 0.5)
    assert_equal(hsv[1], 0.5)
    assert_equal(hsv[2], 0.4)
    var rgb = _floats(hsv_to_rgb(0.5, 0.5, 0.4))
    assert_equal(rgb[0], 0.2)
    assert_equal(rgb[1], 0.4)
    assert_equal(rgb[2], 0.4)


def test_results_that_stay_ints() raises:
    var grey = rgb_to_hsv(1, 1, 1)  # v is the largest argument, as given
    assert_true(_is_int(grey[2]))
    assert_equal(Int(py=grey[2]), 1)
    var m2 = hls_to_rgb(0, 1, 2)  # l+s-(l*s) on ints is an int
    assert_true(_is_int(m2[0]))
    assert_true(not _is_int(m2[1]))


def test_ints_beyond_float_precision_are_exact() raises:
    # Ints a Float64 cannot hold: a port computing on floats alone gets the last digits wrong.
    var big = PythonObject(2) ** PythonObject(53) + PythonObject(1)
    var hls = rgb_to_hls(0, -1, big)
    assert_equal(
        Float64(py=hls[1]), 4503599627370496.0
    )  # floats alone: ...495.5
    var hsv = rgb_to_hsv(0, -4503599627370497, 13510798882111488)
    assert_equal(Float64(py=hsv[1]), 1.3333333333333335)  # floats alone: ...333
    assert_true(
        Bool(hsv[2] == PythonObject(13510798882111488))
    )  # v: the caller's own int


def test_division_by_zero_raises_like_python() raises:
    var raised = False
    try:
        _ = rgb_to_hls(0.0, -0.5, 2.5)
    except e:
        raised = String(e).startswith("ZeroDivisionError")
    assert_true(raised)


def main() raises:
    TestSuite.discover_tests[__functions_in_module()]().run()

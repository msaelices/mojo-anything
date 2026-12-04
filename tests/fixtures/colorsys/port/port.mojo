# Port of CPython's colorsys (Lib/colorsys.py, Python 3.13).
#
# The original is untyped: callers pass floats or ints, and some results are an argument
# returned as it was (an int stays an int). So the arguments and results are PythonObjects,
# declared by these signatures, and the arithmetic runs on Float64:
#
# - Fast path: when every argument is at most 2**52 in size, Python's int arithmetic here
#   (sums, differences, int / int) is exact in Float64, and int / int rounds the same way.
# - Beyond that, the few operations Python does on exact ints run on the PythonObjects, so
#   the result is Python's own; everything else stays Float64.
from std.math import copysign, isinf, isnan, trunc
from std.python import PythonObject

comptime ONE_THIRD: Float64 = 1.0 / 3.0
comptime ONE_SIXTH: Float64 = 1.0 / 6.0
comptime TWO_THIRD: Float64 = 2.0 / 3.0
# Ints up to this size add, subtract and divide exactly as Float64.
comptime EXACT: Float64 = 4503599627370496.0  # 2**52


def _small(a: Float64, b: Float64, c: Float64) -> Bool:
    return abs(a) <= EXACT and abs(b) <= EXACT and abs(c) <= EXACT


def _div(a: Float64, b: Float64) raises -> Float64:
    if b == 0.0:
        raise Error("ZeroDivisionError: division by zero")
    return a / b


def _mod1(x: Float64) -> Float64:
    """Python's `x % 1.0`: fmod (here x - trunc(x), which is exact), then its sign rule.
    """
    var m = x - trunc(x)
    if m != 0.0:
        if m < 0.0:
            m += 1.0
    else:
        m = copysign(0.0, 1.0)
    return m


def _hue(
    rc: Float64, gc: Float64, bc: Float64, r_is_max: Bool, g_is_max: Bool
) -> Float64:
    var h: Float64
    if r_is_max:
        h = bc - gc
    elif g_is_max:
        h = 2.0 + rc - bc
    else:
        h = 4.0 + gc - rc
    return _mod1(h / 6.0)


def rgb_to_yiq(
    r: PythonObject, g: PythonObject, b: PythonObject
) raises -> Tuple[PythonObject, PythonObject, PythonObject]:
    """Original: rgb_to_yiq(r, g, b). Every operation mixes in a float, so Float64 is exact
    Python for any int."""
    var rf = Float64(py=r)
    var gf = Float64(py=g)
    var bf = Float64(py=b)
    var y = 0.30 * rf + 0.59 * gf + 0.11 * bf
    var i = 0.74 * (rf - y) - 0.27 * (bf - y)
    var q = 0.48 * (rf - y) + 0.41 * (bf - y)
    return (PythonObject(y), PythonObject(i), PythonObject(q))


def yiq_to_rgb(
    y: PythonObject, i: PythonObject, q: PythonObject
) raises -> Tuple[PythonObject, PythonObject, PythonObject]:
    """Original: yiq_to_rgb(y, i, q)."""
    var yf = Float64(py=y)
    var i_f = Float64(py=i)
    var qf = Float64(py=q)
    var r = yf + 0.9468822170900693 * i_f + 0.6235565819861433 * qf
    var g = yf - 0.27478764629897834 * i_f - 0.6356910791873801 * qf
    var b = yf - 1.1085450346420322 * i_f + 1.7090069284064666 * qf
    if r < 0.0:
        r = 0.0
    if g < 0.0:
        g = 0.0
    if b < 0.0:
        b = 0.0
    if r > 1.0:
        r = 1.0
    if g > 1.0:
        g = 1.0
    if b > 1.0:
        b = 1.0
    return (PythonObject(r), PythonObject(g), PythonObject(b))


def rgb_to_hls(
    r: PythonObject, g: PythonObject, b: PythonObject
) raises -> Tuple[PythonObject, PythonObject, PythonObject]:
    """Original: rgb_to_hls(r, g, b)."""
    var rf = Float64(py=r)
    var gf = Float64(py=g)
    var bf = Float64(py=b)
    if not _small(rf, gf, bf):
        # Exact ints: Python's max, min, sums, differences and divisions.
        var maxo = r
        if g > maxo:
            maxo = g
        if b > maxo:
            maxo = b
        var mino = r
        if g < mino:
            mino = g
        if b < mino:
            mino = b
        var sumo = maxo + mino
        var rangeo = maxo - mino
        var lo = sumo / PythonObject(2.0)
        if mino == maxo:
            return (PythonObject(0.0), lo, PythonObject(0.0))
        var so: PythonObject
        if lo <= PythonObject(0.5):
            if sumo == PythonObject(0):
                raise Error("ZeroDivisionError: division by zero")
            so = rangeo / sumo
        else:
            var d = PythonObject(2.0) - maxo - mino
            if d == PythonObject(0):
                raise Error("ZeroDivisionError: float division by zero")
            so = rangeo / d
        if rangeo == PythonObject(0):
            raise Error("ZeroDivisionError: division by zero")
        var rc = Float64(py=(maxo - r) / rangeo)
        var gc = Float64(py=(maxo - g) / rangeo)
        var bc = Float64(py=(maxo - b) / rangeo)
        var h = _hue(rc, gc, bc, Bool(r == maxo), Bool(g == maxo))
        return (PythonObject(h), lo, so)
    var maxc = rf
    if gf > maxc:
        maxc = gf
    if bf > maxc:
        maxc = bf
    var minc = rf
    if gf < minc:
        minc = gf
    if bf < minc:
        minc = bf
    var sumc = maxc + minc
    var rangec = maxc - minc
    var l = sumc / 2.0
    if minc == maxc:
        return (PythonObject(0.0), PythonObject(l), PythonObject(0.0))
    var s: Float64
    if l <= 0.5:
        s = _div(rangec, sumc)
    else:
        s = _div(rangec, 2.0 - maxc - minc)  # Not always 2.0-sumc: gh-106498.
    var rc = _div(maxc - rf, rangec)
    var gc = _div(maxc - gf, rangec)
    var bc = _div(maxc - bf, rangec)
    var h = _hue(rc, gc, bc, rf == maxc, gf == maxc)
    return (PythonObject(h), PythonObject(l), PythonObject(s))


def _v(m1: Float64, m2: Float64, hue_in: Float64) -> Tuple[Float64, Bool]:
    """colorsys._v: the value, and whether it is m2 itself (which may be an int).
    """
    var hue = _mod1(hue_in)
    if hue < ONE_SIXTH:
        return (m1 + (m2 - m1) * hue * 6.0, False)
    if hue < 0.5:
        return (m2, True)
    if hue < TWO_THIRD:
        return (m1 + (m2 - m1) * (TWO_THIRD - hue) * 6.0, False)
    return (m1, False)


def hls_to_rgb(
    h: PythonObject, l: PythonObject, s: PythonObject
) raises -> Tuple[PythonObject, PythonObject, PythonObject]:
    """Original: hls_to_rgb(h, l, s)."""
    var hf = Float64(py=h)
    var lf = Float64(py=l)
    var sf = Float64(py=s)
    if sf == 0.0:
        return (l, l, l)
    var m2: Float64
    var m2o: PythonObject
    if lf <= 0.5:
        m2 = lf * (1.0 + sf)
        m2o = PythonObject(m2)
    else:
        var ints = True  # only Python ints (bools included) have bit_length
        try:
            _ = l.bit_length
            _ = s.bit_length
        except:
            ints = False
        if ints:  # l+s-(l*s) on ints stays an int, exact in Python
            m2o = l + s - l * s
            m2 = Float64(py=m2o)
        else:
            m2 = lf + sf - (lf * sf)
            m2o = PythonObject(m2)
    var m1 = 2.0 * lf - m2
    var out = List[PythonObject]()
    for hue in [hf + ONE_THIRD, hf, hf - ONE_THIRD]:
        var v = _v(m1, m2, hue)
        out.append(m2o if v[1] else PythonObject(v[0]))
    return (out[0], out[1], out[2])


def rgb_to_hsv(
    r: PythonObject, g: PythonObject, b: PythonObject
) raises -> Tuple[PythonObject, PythonObject, PythonObject]:
    """Original: rgb_to_hsv(r, g, b). v is the largest argument, returned as it was.
    """
    var rf = Float64(py=r)
    var gf = Float64(py=g)
    var bf = Float64(py=b)
    if not _small(rf, gf, bf):
        var maxo = r
        if g > maxo:
            maxo = g
        if b > maxo:
            maxo = b
        var mino = r
        if g < mino:
            mino = g
        if b < mino:
            mino = b
        var rangeo = maxo - mino
        if mino == maxo:
            return (PythonObject(0.0), PythonObject(0.0), maxo)
        if maxo == PythonObject(0) or rangeo == PythonObject(0):
            raise Error("ZeroDivisionError: division by zero")
        var so = rangeo / maxo
        var rc = Float64(py=(maxo - r) / rangeo)
        var gc = Float64(py=(maxo - g) / rangeo)
        var bc = Float64(py=(maxo - b) / rangeo)
        var h = _hue(rc, gc, bc, Bool(r == maxo), Bool(g == maxo))
        return (PythonObject(h), so, maxo)
    var maxc = rf
    var v = r
    if gf > maxc:
        maxc = gf
        v = g
    if bf > maxc:
        maxc = bf
        v = b
    var minc = rf
    if gf < minc:
        minc = gf
    if bf < minc:
        minc = bf
    var rangec = maxc - minc
    if minc == maxc:
        return (PythonObject(0.0), PythonObject(0.0), v)
    var s = _div(rangec, maxc)
    var rc = _div(maxc - rf, rangec)
    var gc = _div(maxc - gf, rangec)
    var bc = _div(maxc - bf, rangec)
    var h = _hue(rc, gc, bc, rf == maxc, gf == maxc)
    return (PythonObject(h), PythonObject(s), v)


def hsv_to_rgb(
    h: PythonObject, s: PythonObject, v: PythonObject
) raises -> Tuple[PythonObject, PythonObject, PythonObject]:
    """Original: hsv_to_rgb(h, s, v). v is returned as it was."""
    var hf = Float64(py=h)
    var sf = Float64(py=s)
    var vf = Float64(py=v)
    if sf == 0.0:
        return (v, v, v)
    var x = hf * 6.0
    if isinf(x):
        raise Error("OverflowError: cannot convert float infinity to integer")
    if isnan(x):
        raise Error("ValueError: cannot convert float NaN to integer")
    var whole = trunc(x)  # int(h*6.0), exact as a float
    var f = x - whole
    var p = PythonObject(vf * (1.0 - sf))
    var q = PythonObject(vf * (1.0 - sf * f))
    var t = PythonObject(vf * (1.0 - sf * (1.0 - f)))
    # int(h*6.0) % 6, exactly: on an Int while it fits, else Python's float % (exact too).
    var i: Float64
    if abs(whole) < 9.0e18:
        i = Float64(Int(whole) % 6)
    else:
        i = Float64(py=PythonObject(whole) % PythonObject(6.0))
    if i == 0.0:
        return (v, t, p)
    if i == 1.0:
        return (q, v, p)
    if i == 2.0:
        return (p, v, t)
    if i == 3.0:
        return (p, q, v)
    if i == 4.0:
        return (t, p, v)
    return (v, p, q)

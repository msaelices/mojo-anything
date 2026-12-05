# Port of TheAlgorithms/Python's hashes/adler32.py (MIT).
#
# Python iterates a str by code point and `ord` gives each one. The original takes both sums
# modulo 65521 after every code point; the result is the same if the modulo is taken once per
# chunk, as zlib does, so the port sums a chunk of code points with SIMD and reduces after it.
# Over n values x_0..x_{n-1}, from sums a and b:
#   a' = a + sum(x_j)
#   b' = b + n*a + sum((n - j) * x_j) = b + n*a + n*sum(x_j) - sum(j * x_j)
# With n <= CHUNK = 4096 and x_j <= 0x10FFFF, every term stays below 2**45: UInt64 never wraps.
# A String of ASCII bytes is its own list of code points; any other is decoded from its UTF-8
# first.
from std.sys import simd_width_of

comptime MOD_ADLER = 65521
comptime CHUNK = 4096
comptime W = simd_width_of[DType.uint64]()


def _chunk[
    dt: DType
](xs: Span[Scalar[dt], _], start: Int, n: Int, mut a: UInt64, mut b: UInt64):
    """Adds xs[start:start+n] to the sums, reduced modulo MOD_ADLER at the end.
    """
    var p = xs.unsafe_ptr()
    var sx = SIMD[DType.uint64, W](0)  # per lane: sum of x_j
    var sjx = SIMD[DType.uint64, W](0)  # per lane: sum of j * x_j
    var j = SIMD[DType.uint64, W](0)
    for k in range(W):
        j[k] = UInt64(k)
    var i = 0
    while i + W <= n:  # every load is inside xs: i + W <= n <= len(xs) - start
        var x = p.unsafe_load[width=W](start + i).cast[DType.uint64]()
        sx += x
        sjx += j * x
        j += UInt64(W)
        i += W
    var sum_x = sx.reduce_add()
    var sum_jx = sjx.reduce_add()
    while i < n:
        var x = UInt64(xs[start + i])
        sum_x += x
        sum_jx += UInt64(i) * x
        i += 1
    var count = UInt64(n)
    b = (b + count * a + count * sum_x - sum_jx) % MOD_ADLER
    a = (a + sum_x) % MOD_ADLER


def _sums[dt: DType](xs: Span[Scalar[dt], _]) -> Int:
    var a: UInt64 = 1
    var b: UInt64 = 0
    var start = 0
    while start < len(xs):
        var n = min(CHUNK, len(xs) - start)
        _chunk(xs, start, n, a, b)
        start += n
    return Int((b << 16) | a)


def _decoded_sums(bytes: Span[Byte, _]) -> Int:
    """The sums over the code points of valid UTF-8, decoded one chunk at a time into a buffer:
    the lead byte gives the length, and the bytes it promises are there. A String from Python
    always is valid UTF-8; one built with `unsafe_from_utf8` from bad bytes could be read past
    its end.
    """
    var a: UInt64 = 1
    var b: UInt64 = 0
    var buffer = List[UInt32](length=CHUNK, fill=0)
    var out = buffer.unsafe_ptr()
    var p = bytes.unsafe_ptr()
    var n = len(bytes)
    var i = 0
    var k = 0
    while i < n:
        var b0 = UInt32(p[unsafe_offset=i])
        var cp: UInt32
        if b0 < 0x80:
            cp = b0
            i += 1
        elif b0 < 0xE0:
            cp = ((b0 & 0x1F) << 6) | (UInt32(p[unsafe_offset=i + 1]) & 0x3F)
            i += 2
        elif b0 < 0xF0:
            cp = (
                ((b0 & 0x0F) << 12)
                | ((UInt32(p[unsafe_offset=i + 1]) & 0x3F) << 6)
                | (UInt32(p[unsafe_offset=i + 2]) & 0x3F)
            )
            i += 3
        else:
            cp = (
                ((b0 & 0x07) << 18)
                | ((UInt32(p[unsafe_offset=i + 1]) & 0x3F) << 12)
                | ((UInt32(p[unsafe_offset=i + 2]) & 0x3F) << 6)
                | (UInt32(p[unsafe_offset=i + 3]) & 0x3F)
            )
            i += 4
        out[unsafe_offset=k] = cp
        k += 1
        if k == CHUNK:
            _chunk(Span(buffer), 0, k, a, b)
            k = 0
    _chunk(Span(buffer), 0, k, a, b)
    return Int((b << 16) | a)


def adler32(plain_text: String) raises -> Int:
    """Original: adler32(plain_text: str) -> int. Function implements adler-32 hash.
    """
    var bytes = plain_text.as_bytes()
    var high: UInt8 = 0
    for byte in bytes:
        high |= byte
    if high < 0x80:  # ASCII: one byte, one code point
        return _sums(bytes)
    return _decoded_sums(bytes)

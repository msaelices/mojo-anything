# Port of TheAlgorithms/Python's strings/levenshtein_distance.py (MIT).
#
# Python measures and walks a str by code point, so both words become lists of code points
# first. The original fills an O(n·m) table; the distance it computes is the same whatever the
# method, so the port computes it with Myers' bit-parallel algorithm (Myers 1999, in the block
# form for words longer than 64 code points): one machine word holds 64 cells of a column, so the
# work is O(⌈m/64⌉·n). Its match table holds a word of bits per block for each distinct code
# point of the shorter word; when that would pass _PEQ_LIMIT words (long words of thousands of
# distinct code points), the original's table, on two rows, runs instead, so memory stays
# bounded. Both functions of the original compute the same distance (one appends to its row,
# the other writes in place), so they share it.


def _codepoints(s: String) -> List[UInt32]:
    var bytes = s.as_bytes()
    var out = List[UInt32](capacity=len(bytes))
    var ascii = True
    for b in bytes:
        if b >= 0x80:
            ascii = False
            break
    if ascii:  # one byte is one code point
        for b in bytes:
            out.append(UInt32(b))
        return out^
    for cp in s.codepoints():
        out.append(cp.to_u32())
    return out^


comptime _HIGH: UInt64 = 1 << 63
# The most words of bits the match table may take: 2 MiB.
comptime _PEQ_LIMIT = 1 << 18


def _table(pattern: List[UInt32], text: List[UInt32]) -> Int:
    """The original's method: the table, one row at a time, two rows swapped."""
    var m = len(pattern)
    var previous = List[Int](capacity=m + 1)
    for j in range(m + 1):
        previous.append(j)
    var current = List[Int](length=m + 1, fill=0)
    for i in range(len(text)):
        var c = text[i]
        current[0] = i + 1
        for j in range(m):
            var cost = 1 if c != pattern[j] else 0
            current[j + 1] = min(
                previous[j + 1] + 1, current[j] + 1, previous[j] + cost
            )
        swap(previous, current)
    return previous[m]


def _myers(pattern: List[UInt32], text: List[UInt32]) -> Int:
    """The distance between pattern (not empty) and text, by columns of 64 cells.

    Each block keeps the vertical deltas of its 64 cells as two bit vectors (+1 and -1). The
    horizontal delta leaving a block's last cell enters the next block, which carries the
    addition's carry too (Myers 1999, "advance_block").
    """
    var m = len(pattern)
    var words = (m + 63) // 64

    # Rows of the match table: one per distinct code point of the pattern, and row 0 for code
    # points it does not hold. Code points below 256 find their row in an array, others in a
    # dictionary.
    var small = List[Int](length=256, fill=0)
    var large = Dict[UInt32, Int]()
    var rows = 1
    var row_of = List[Int](capacity=m)
    for i in range(m):
        var cp = pattern[i]
        var row: Int
        if cp < 256:
            row = small[Int(cp)]
            if row == 0:
                row = rows
                small[Int(cp)] = row
                rows += 1
        else:
            row = large.get(cp, 0)
            if row == 0:
                row = rows
                large[cp] = row
                rows += 1
        row_of.append(row)
    if rows * words > _PEQ_LIMIT:
        return _table(pattern, text)
    var peq = List[UInt64](length=rows * words, fill=0)
    for i in range(m):
        peq[row_of[i] * words + i // 64] |= UInt64(1) << UInt64(i % 64)

    var vp = List[UInt64](length=words, fill=~UInt64(0))
    var vn = List[UInt64](length=words, fill=0)
    var last = UInt64(1) << UInt64((m - 1) % 64)
    var score = m
    for k in range(len(text)):
        var cp = text[k]
        var row: Int
        if cp < 256:
            row = small[Int(cp)]
        else:
            row = large.get(cp, 0)
        var base = row * words
        var hin = 1  # the top row grows by one per column
        for w in range(words):
            var eq = peq[base + w]
            var pv = vp[w]
            var mv = vn[w]
            var xv = eq | mv
            if hin < 0:
                eq |= 1
            var xh = (((eq & pv) + pv) ^ pv) | eq
            var ph = mv | ~(xh | pv)
            var mh = pv & xh
            var top = last if w == words - 1 else _HIGH
            var hout = 0
            if ph & top:
                hout = 1
            elif mh & top:
                hout = -1
            ph <<= 1
            mh <<= 1
            if hin < 0:
                mh |= 1
            elif hin > 0:
                ph |= 1
            vp[w] = mh | ~(xv | ph)
            vn[w] = ph & xv
            hin = hout
        score += hin
    return score


def _distance(var first: List[UInt32], var second: List[UInt32]) -> Int:
    """The shorter word is the pattern (fewer blocks); a shared prefix and suffix cost nothing.
    """
    if len(first) < len(second):
        swap(first, second)
    var n = len(first)
    var m = len(second)
    var start = 0
    while start < m and first[start] == second[start]:
        start += 1
    while m > start and first[n - 1] == second[m - 1]:
        n -= 1
        m -= 1
    if m == start:
        return n - start
    var pattern = List[UInt32](capacity=m - start)
    for i in range(start, m):
        pattern.append(second[i])
    var text = List[UInt32](capacity=n - start)
    for i in range(start, n):
        text.append(first[i])
    return _myers(pattern, text)


def levenshtein_distance(first_word: String, second_word: String) raises -> Int:
    """Original: levenshtein_distance(first_word: str, second_word: str) -> int.
    """
    return _distance(_codepoints(first_word), _codepoints(second_word))


def levenshtein_distance_optimized(
    first_word: String, second_word: String
) raises -> Int:
    """Original: levenshtein_distance_optimized(first_word: str, second_word: str) -> int.
    """
    return _distance(_codepoints(first_word), _codepoints(second_word))

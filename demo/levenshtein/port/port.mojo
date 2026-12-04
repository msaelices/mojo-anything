# Port of TheAlgorithms/Python's strings/levenshtein_distance.py (MIT).
#
# Python measures and walks a str by code point, so both words become lists of code points
# first; the dynamic programming then runs on two rows of Ints, as the original does. Both
# functions of the original compute the same distance (one appends to its row, the other writes
# in place), so they share it.


def _codepoints(s: String) -> List[UInt32]:
    var out = List[UInt32](capacity=s.byte_length())
    for cp in s.codepoints():
        out.append(cp.to_u32())
    return out^


def _distance(first: List[UInt32], second: List[UInt32]) -> Int:
    """The longer word walks the outer loop, the shorter one indexes the rows.
    """
    if len(first) < len(second):
        return _distance(second, first)
    var n = len(second)
    if n == 0:
        return len(first)
    var previous = List[Int](capacity=n + 1)
    for j in range(n + 1):
        previous.append(j)
    var current = List[Int](length=n + 1, fill=0)
    for i in range(len(first)):
        var c1 = first[i]
        current[0] = i + 1
        for j in range(n):
            var insertions = previous[j + 1] + 1
            var deletions = current[j] + 1
            var substitutions = previous[j] + (1 if c1 != second[j] else 0)
            current[j + 1] = min(insertions, deletions, substitutions)
        swap(previous, current)
    return previous[n]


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

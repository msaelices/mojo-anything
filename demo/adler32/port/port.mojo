# Port of TheAlgorithms/Python's hashes/adler32.py (MIT).
#
# Python iterates a str by code point and `ord` gives each one, so the port walks the String's
# code points; both sums stay below 65521, so `Int` never overflows.

comptime MOD_ADLER = 65521


def adler32(plain_text: String) raises -> Int:
    """Original: adler32(plain_text: str) -> int. Function implements adler-32 hash.
    """
    var a = 1
    var b = 0
    for cp in plain_text.codepoints():
        a = (a + Int(cp.to_u32())) % MOD_ADLER
        b = (b + a) % MOD_ADLER
    return (b << 16) | a

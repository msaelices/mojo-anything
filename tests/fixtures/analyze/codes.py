"""An Enum and a defaultdict: both rewritten, neither a call into Python."""

from collections import defaultdict
from enum import Enum


class Kind(Enum):
    LOW = 1
    HIGH = 2


def tally(text: str) -> int:
    counts = defaultdict(int)
    for ch in text:
        counts[ch] += 1
    return max(counts.values(), default=0) + (Kind.HIGH.value if text else Kind.LOW.value)

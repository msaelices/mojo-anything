"""A pattern from a sibling module still needs a regex, however it is imported."""

import patterns
from patterns import WORD


def first(text: str) -> str:
    return WORD.findall(text)[0]


def count(text: str) -> int:
    return len(patterns.WORD.findall(text))

"""A compiled pattern at module level still needs a regex."""

import re

WORD = re.compile(r"[a-z]+")


def words(text: str) -> list[str]:
    return WORD.findall(text)

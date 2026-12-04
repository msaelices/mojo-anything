"""Needs a regex: Mojo's standard library has none."""

import re


def words(text: str) -> list[str]:
    return re.findall(r"[a-z]+", text.lower())

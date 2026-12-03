"""Imports the unit's file a second time under another name, as a package path would.
Collected only when named explicitly (its name does not start with test_)."""

import importlib.util
import sys
from pathlib import Path

from textkit import add

spec = importlib.util.spec_from_file_location("pkg_textkit", Path(__file__).resolve().parent.parent / "textkit" / "textkit.py")
copy = importlib.util.module_from_spec(spec)
sys.modules["pkg_textkit"] = copy
spec.loader.exec_module(copy)


def test_both():
    assert add(1, 2) == copy.add(1, 2)

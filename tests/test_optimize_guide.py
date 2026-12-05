"""The optimization guide: every Mojo example prints what the guide says it prints."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from mojo_anything import capabilities

GUIDE = Path(__file__).resolve().parent.parent / "skills" / "mojo-anything" / "optimize.md"
BLOCK = re.compile(r"```mojo\n(.*?)```\s*```output\n(.*?)```", re.S)


def test_every_code_block_is_mojo_followed_by_its_output():
    text = GUIDE.read_text()
    fences = {f.strip() for f in re.findall(r"^\s*```(.*)$", text, re.M)}
    assert fences == {"mojo", "output", ""}, fences
    assert text.count("```mojo") == len(BLOCK.findall(text)) >= 2


@pytest.mark.skipif(not (capabilities.installed_compiler() or "").startswith("1.2."), reason="the guide's examples are checked on Mojo 1.2")
@pytest.mark.parametrize(("code", "out"), BLOCK.findall(GUIDE.read_text()))
def test_the_example_prints_what_the_guide_says(code, out, tmp_path):
    source = tmp_path / "example.mojo"
    source.write_text(code)
    run = subprocess.run(["mojo", "run", str(source)], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600, cwd=tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "warning" not in run.stderr, run.stderr
    assert run.stdout == out

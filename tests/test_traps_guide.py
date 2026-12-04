"""The Python-to-Mojo traps guide: every example prints what the guide says it prints."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from mojo_anything import capabilities

GUIDE = Path(__file__).resolve().parent.parent / "skills" / "mojo-anything" / "languages" / "python.md"
BLOCK = re.compile(r"```(python|mojo)\n(.*?)```\s*```output\n(.*?)```", re.S)


def _examples() -> list[tuple[str, str, str, str]]:
    text = GUIDE.read_text()
    found = []
    for section in re.split(r"^## ", text, flags=re.M)[1:]:
        title = section.splitlines()[0]
        found += [(title, lang, code, out) for lang, code, out in BLOCK.findall(section)]
    return found


def test_every_trap_shows_python_and_mojo_with_their_output():
    text = GUIDE.read_text()
    sections = re.split(r"^## ", text, flags=re.M)[1:]
    assert len(sections) >= 9
    for section in sections:
        langs = [lang for lang, _, _ in BLOCK.findall(section)]
        assert langs == ["python", "mojo"], f"{section.splitlines()[0]}: {langs}"
    # Every code block is Python or Mojo followed by its output: none is left unchecked.
    fences = {f.strip() for f in re.findall(r"^\s*```(.*)$", text, re.M)}
    assert fences == {"python", "mojo", "output", ""}, fences
    assert text.count("```python") + text.count("```mojo") == len(_examples())


@pytest.mark.parametrize(("title", "code", "out"), [(t, c, o) for t, lang, c, o in _examples() if lang == "python"])
def test_the_python_side_prints_what_the_guide_says(title, code, out):
    run = subprocess.run([sys.executable, "-c", code], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    assert run.stdout == out, title


@pytest.mark.skipif(not (capabilities.installed_compiler() or "").startswith("1.2."), reason="the guide's Mojo examples are checked on Mojo 1.2")
@pytest.mark.parametrize(("title", "code", "out"), [(t, c, o) for t, lang, c, o in _examples() if lang == "mojo"])
def test_the_mojo_side_prints_what_the_guide_says(title, code, out, tmp_path):
    source = tmp_path / "example.mojo"
    source.write_text(code)
    run = subprocess.run(["mojo", "run", str(source)], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600, cwd=tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout == out, title

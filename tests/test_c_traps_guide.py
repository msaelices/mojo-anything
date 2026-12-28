"""The C-to-Mojo traps guide (#20): every example prints what the guide says it prints."""

from __future__ import annotations

import platform
import re
import subprocess
import sys
from pathlib import Path

import pytest

from mojo_anything import c_unit, capabilities

GUIDE = Path(__file__).resolve().parent.parent / "skills" / "mojo-anything" / "languages" / "c.md"
BLOCK = re.compile(r"```(c|mojo)\n(.*?)```\s*```output\n(.*?)```", re.S)


def _examples() -> list[tuple[str, str, str, str]]:
    found = []
    for section in re.split(r"^## ", GUIDE.read_text(), flags=re.M)[1:]:
        title = section.splitlines()[0]
        found += [(title, lang, code, out) for lang, code, out in BLOCK.findall(section)]
    return found


def test_every_trap_shows_c_and_mojo_with_their_output():
    text = GUIDE.read_text()
    sections = re.split(r"^## ", text, flags=re.M)[1:]
    assert len(sections) >= 8
    for section in sections:
        assert [lang for lang, _, _ in BLOCK.findall(section)] == ["c", "mojo"], section.splitlines()[0]
    fences = {f.strip() for f in re.findall(r"^\s*```(.*)$", text, re.M)}
    assert fences == {"c", "mojo", "output", ""}, fences
    assert text.count("```c\n") + text.count("```mojo\n") == len(_examples())


@pytest.mark.skipif(sys.platform != "linux" or platform.machine() != "x86_64",
                    reason="the guide's C outputs are those of x86-64 Linux (a plain char is signed there)")
@pytest.mark.parametrize(("title", "code", "out"), [(t, c, o) for t, lang, c, o in _examples() if lang == "c"])
def test_the_c_side_prints_what_the_guide_says(title, code, out, tmp_path):
    (tmp_path / "example.c").write_text(code)
    build = subprocess.run([*c_unit.compiler(), "-std=c11", "-O2", "-Wall", "-Werror", "example.c", "-o", "example"],
                           cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert build.returncode == 0, build.stderr
    run = subprocess.run([str(tmp_path / "example")], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0 and run.stdout == out, (title, run.stdout)


@pytest.mark.skipif(not (capabilities.installed_compiler() or "").startswith("1.3."), reason="the guide's Mojo examples are checked on Mojo 1.3")
@pytest.mark.parametrize(("title", "code", "out"), [(t, c, o) for t, lang, c, o in _examples() if lang == "mojo"])
def test_the_mojo_side_prints_what_the_guide_says(title, code, out, tmp_path):
    source = tmp_path / "example.mojo"
    source.write_text(code)
    run = subprocess.run(["mojo", "run", str(source)], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600, cwd=tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "warning" not in run.stderr, run.stderr  # a guide shows no deprecated spelling
    assert run.stdout == out, title

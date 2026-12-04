"""The skill as installed: its manifest, its front matter, and the script it runs the tools with."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "mojo-anything" / "SKILL.md"
SCRIPT = ROOT / "bin" / "mojo-anything"


def _front_matter(text: str) -> dict[str, str]:
    head = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert head, "SKILL.md starts with YAML front matter"
    return dict(line.split(": ", 1) for line in head.group(1).splitlines())


def test_the_skill_names_itself_and_says_when_to_use_it():
    meta = _front_matter(SKILL.read_text())
    assert meta["name"] == SKILL.parent.name
    assert "Mojo" in meta["description"] and len(meta["description"]) <= 1024


def test_the_marketplace_installs_the_skill_with_the_tooling():
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text())
    (plugin,) = market["plugins"]
    assert plugin["source"] == "./"  # the whole checkout: bin/mojo-anything comes along
    assert [(ROOT / s / "SKILL.md").is_file() for s in plugin["skills"]] == [True]


def test_every_tool_the_skill_runs_is_one_the_script_runs():
    allowed = re.search(r'tools="([^"]+)"', SCRIPT.read_text()).group(1).split()
    used = set(re.findall(r"\$MA (\w+)", SKILL.read_text()))
    assert used and used <= set(allowed), used - set(allowed)
    assert all((ROOT / "mojo_anything" / f"{tool}.py").is_file() for tool in allowed)


@pytest.mark.skipif(shutil.which("pixi") is None, reason="needs pixi")
def test_the_script_runs_a_tool_from_another_folder(tmp_path):
    unit = tmp_path / "shapes.py"
    shutil.copy(ROOT / "tests" / "fixtures" / "analyze" / "shapes.py", unit)
    run = subprocess.run([str(SCRIPT), "analyze", "shapes.py"], cwd=tmp_path, capture_output=True, text=True, timeout=600)
    assert run.returncode == 1 and "shapes.py: not portable today" in run.stdout, run.stdout + run.stderr
    usage = subprocess.run([str(SCRIPT), "rm"], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert usage.returncode == 2 and "usage: mojo-anything" in usage.stderr

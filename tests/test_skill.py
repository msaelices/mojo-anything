"""The skill as installed: its manifest, its front matter, and the script it runs the tools with."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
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
    unit = tmp_path / "counting.py"
    shutil.copy(ROOT / "tests" / "fixtures" / "analyze" / "counting.py", unit)
    run = subprocess.run([str(SCRIPT), "analyze", "counting.py"], cwd=tmp_path, capture_output=True, text=True, timeout=600)
    assert run.returncode == 1 and "counting.py: not portable today" in run.stdout, run.stdout + run.stderr
    # A module in the folder the script runs from, named like one the tools import, does not
    # replace it. (Next to the unit it would: the original imports from its own folder.)
    (tmp_path / "src").mkdir()
    shutil.move(unit, tmp_path / "src" / "counting.py")
    decoy = "import os, sys, traceback\ntraceback.print_stack()\nprint('decoy imported by', sys.argv, os.getpid(), sys.path, file=sys.stderr)\nraise SystemExit(7)\n"
    (tmp_path / "random.py").write_text(decoy)
    (tmp_path / "ast.py").write_text(decoy)
    env = {**os.environ, "PYTHONPATH": ":.:relative"}  # entries that mean the current folder
    again = subprocess.run([str(SCRIPT), "analyze", "src/counting.py"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=600)
    assert again.returncode == 1 and "counting.py: not portable today" in again.stdout, again.stdout + again.stderr
    usage = subprocess.run([str(SCRIPT), "rm"], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert usage.returncode == 2 and "usage: mojo-anything" in usage.stderr


class _Parsed(Exception):
    pass


def test_every_command_the_skill_gives_parses(monkeypatch):
    """Each `$MA` line of the skill, parsed by the tool's own argument parser (not run)."""
    import argparse
    import importlib
    import shlex

    real = argparse.ArgumentParser.parse_args

    def parse_only(self, args=None, namespace=None):
        real(self, args, namespace)  # exits 2 on anything the tool refuses
        raise _Parsed

    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", parse_only)
    for line in re.findall(r"^\$MA (.+)$", SKILL.read_text(), re.M):
        words = shlex.split(line.split("#")[0].replace("[", "").replace("]", ""))
        tool, args = words[0], [w.replace("<unit>", "unit") for w in words[1:]]
        with pytest.raises(_Parsed):
            importlib.import_module(f"mojo_anything.{tool}").main(args)


def test_tools_name_their_commands_as_the_user_runs_them(monkeypatch):
    from mojo_anything import command

    monkeypatch.delenv("MOJO_ANYTHING_CLI", raising=False)
    assert command("bridge") == "python -m mojo_anything.bridge"
    monkeypatch.setenv("MOJO_ANYTHING_CLI", "../ma/bin/mojo-anything")
    assert command("bridge") == "../ma/bin/mojo-anything bridge"
    monkeypatch.setenv("MOJO_ANYTHING_CLI", "my tools/bin/mojo-anything")
    assert command("gate") == "'my tools/bin/mojo-anything' gate"


def test_generated_files_name_the_wrapper_whoever_generated_them():
    """bridge check compares the shim with what bridge generates: its text must not depend on how
    bridge was started, or a folder built through the wrapper would fail a check run as a module."""
    from mojo_anything import bridge

    spec = {"module": "m", "functions": {}}
    assert "mojo-anything bridge refresh" in bridge.shim(spec, {})
    assert "python -m" not in bridge.shim(spec, {}) + bridge.port_template("m", {})

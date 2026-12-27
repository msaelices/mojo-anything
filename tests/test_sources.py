import json
import shutil
import subprocess
from pathlib import Path

import pytest

from mojo_anything import capabilities, sources
from mojo_anything.sources import SourceError

ROOT = Path(__file__).resolve().parent.parent
MIT = "MIT License\n\nCopyright (c) 2026 Someone\n\nPermission is hereby granted...\n"


def _entry(name, **changes):
    entry = {"name": name, "repo": f"https://github.com/someone/{name}", "commit": "a" * 40, "license": "MIT",
             "package": f"src/{name}", "needs": [], "checked": "2026-12-27"}
    return entry | changes


def test_a_well_formed_list_has_no_problems_and_the_committed_ones_are_well_formed():
    assert sources.schema_problems([_entry("a"), _entry("b", needs=["a"])]) == []
    matrix = capabilities.load("1.3")
    assert matrix["sources"] and sources.schema_problems(matrix["sources"]) == []


@pytest.mark.parametrize(("changes", "problem"), [
    ({"commit": "main"}, "full 40-character commit id"),
    ({"repo": "https://gitlab.com/x/y"}, "https://github.com/"),
    ({"license": "GPL-3.0"}, "not one this tool checks"),
    ({"needs": ["nothere"]}, "`needs` lists other sources"),
    ({"needs": ["b"]}, "`needs` lists other sources"),  # itself
    ({"package": "../outside"}, "a folder inside the repository"),
    ({"checked": "yesterday"}, "`checked` is a date"),
    ({"package": "lib/a"}, "imported as `a`"),  # the same module as the first entry
])
def test_a_wrong_entry_is_named(changes, problem):
    problems = sources.schema_problems([_entry("a"), _entry("b", **changes)])
    assert any(problem in p for p in problems), problems
    assert "needs exactly" in sources.schema_problems([{"name": "x"}])[0]


def test_what_a_source_needs_comes_first_and_a_cycle_is_refused():
    matrix = {"mojo": "1.3", "sources": [_entry("c", needs=["b"]), _entry("b", needs=["a"]), _entry("a")]}
    assert [e["name"] for e in sources.order(matrix, "c")] == ["a", "b", "c"]
    assert "a: https://github.com/someone/a at aaaaaaaaaaaa, license MIT" in sources.plan(matrix, "c")
    with pytest.raises(SourceError, match="no source build of 'd'"):
        sources.order(matrix, "d")
    matrix["sources"][2]["needs"] = ["c"]
    with pytest.raises(SourceError, match="need each other"):
        sources.order(matrix, "c")


def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def _repo(tmp_path, name, files):
    repo = tmp_path / "repos" / name
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "m")
    return repo, _git(repo, "rev-parse", "HEAD")


def _local(name, repo, commit, **changes):
    # A local repository stands for GitHub: fetch is given the matrix as is, not checked.
    return _entry(name, repo=repo.as_uri(), commit=commit, **changes)


@pytest.fixture
def two(tmp_path):
    base, base_commit = _repo(tmp_path, "base", {"LICENSE": MIT, "src/base/__init__.mojo": "def twice(x: Int) -> Int:\n    return 2 * x\n"})
    top, top_commit = _repo(tmp_path, "top", {
        "LICENSE": MIT,
        "pkg/top/__init__.mojo": "from base import twice\n\n\ndef four_times(x: Int) -> Int:\n    return twice(twice(x))\n"})
    matrix = {"mojo": "1.3", "sources": [_local("base", base, base_commit, package="src/base"),
                                         _local("top", top, top_commit, package="pkg/top", needs=["base"])]}
    return matrix, base, top


def test_fetch_builds_what_a_program_imports_and_reuses_it(tmp_path, two):
    matrix, base, _ = two
    cache = tmp_path / "cache"
    out = sources.fetch(matrix, "top", "1.3.0", cache_dir=cache)
    assert sorted(p.name for p in out.glob("*.mojoc")) == ["base.mojoc", "top.mojoc"]
    program = tmp_path / "main.mojo"
    program.write_text("from top import four_times\n\n\ndef main():\n    print(four_times(5))\n")
    run = subprocess.run(["mojo", "run", "-I", str(out), str(program)], capture_output=True, text=True)
    assert run.stdout.strip() == "20", run.stdout + run.stderr
    # Built once: a second fetch rebuilds nothing.
    stamps = {p.name: p.stat().st_mtime_ns for p in out.glob("*.mojoc")}
    sources.fetch(matrix, "top", "1.3.0", cache_dir=cache)
    assert {p.name: p.stat().st_mtime_ns for p in out.glob("*.mojoc")} == stamps
    # A new commit of what it needs rebuilds both.
    (base / "src" / "base" / "__init__.mojo").write_text("def twice(x: Int) -> Int:\n    return x + x\n")
    _git(base, "commit", "-qam", "n")
    matrix["sources"][0]["commit"] = _git(base, "rev-parse", "HEAD")
    sources.fetch(matrix, "top", "1.3.0", cache_dir=cache)
    assert all(p.stat().st_mtime_ns != stamps[p.name] for p in out.glob("*.mojoc"))
    assert json.loads((out / "built.json").read_text())["base"] == matrix["sources"][0]["commit"]


def test_a_license_that_is_not_the_named_one_or_none_is_refused(tmp_path):
    repo, commit = _repo(tmp_path, "gpl", {"LICENSE": "GNU GENERAL PUBLIC LICENSE\nVersion 3\n", "x/__init__.mojo": ""})
    with pytest.raises(SourceError, match="is not the MIT license"):
        sources.fetch({"mojo": "1.3", "sources": [_local("x", repo, commit, package="x")]}, "x", "1.3.0", cache_dir=tmp_path / "c")
    repo, commit = _repo(tmp_path, "none", {"x/__init__.mojo": ""})
    with pytest.raises(SourceError, match="no license file"):
        sources.fetch({"mojo": "1.3", "sources": [_local("x", repo, commit, package="x")]}, "x", "1.3.0", cache_dir=tmp_path / "c2")


def test_a_commit_the_repository_lacks_and_a_package_that_does_not_build_are_named(tmp_path):
    repo, commit = _repo(tmp_path, "bad", {"LICENSE": MIT, "x/__init__.mojo": "def f() -> Int:\n    return undefined_name\n"})
    with pytest.raises(SourceError, match="git fetch"):
        sources.fetch({"mojo": "1.3", "sources": [_local("x", repo, "b" * 40, package="x")]}, "x", "1.3.0", cache_dir=tmp_path / "c")
    with pytest.raises(SourceError, match="does not build at"):
        sources.fetch({"mojo": "1.3", "sources": [_local("x", repo, commit, package="x")]}, "x", "1.3.0", cache_dir=tmp_path / "c")
    with pytest.raises(SourceError, match="not a Mojo package"):
        sources.fetch({"mojo": "1.3", "sources": [_local("y", repo, commit, package="LICENSE")]}, "y", "1.3.0", cache_dir=tmp_path / "c")


def test_the_cli_asks_first_and_builds_with_yes(tmp_path, two, capsys, monkeypatch):
    matrix, _, _ = two
    directory = tmp_path / "matrices"
    directory.mkdir()
    full = capabilities.load("1.3") | {"sources": matrix["sources"]}
    (directory / "mojo-1.3.json").write_text(json.dumps(full))
    monkeypatch.setattr(sources, "CACHE_DIR", tmp_path / "cache")
    args = ["--matrix-dir", str(directory), "source"]
    assert capabilities.main(args) == 0 and "top: file://" in capsys.readouterr().out
    assert capabilities.main(args + ["top"]) == 1
    out = capsys.readouterr().out
    assert "nothing is fetched without --yes" in out and "Ask the user" in out and not (tmp_path / "cache").exists()
    assert capabilities.main(args + ["nothere", "--yes"]) == 2 and "no source build of 'nothere'" in capsys.readouterr().err
    assert capabilities.main(args + ["top", "--yes"]) == 0
    built = Path(capsys.readouterr().out.strip())
    assert built.is_relative_to(tmp_path / "cache") and (built / "top.mojoc").is_file()

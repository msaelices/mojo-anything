import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mojo_anything import capabilities, sources
from mojo_anything.sources import SourceError

ROOT = Path(__file__).resolve().parent.parent
MIT = ("MIT License\n\nCopyright (c) 2026 Someone\n\nPermission is hereby granted, free of charge, to any person\n"
       "obtaining a copy of this software...\n")


@pytest.fixture(autouse=True)
def local_repositories(monkeypatch):
    """Local repositories stand for GitHub: file URLs pass the schema, and git may use them."""
    monkeypatch.setattr(sources, "REPO", r"https://github\.com/[\w.-]+/[\w.-]+|file:///\S+")
    monkeypatch.setattr(sources, "PROTOCOLS", ("https", "file"))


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
    ({"package": "a/."}, "a folder inside the repository"),
    ({"package": "src/std"}, "not a name a port can import"),
    ({"repo": 1}, "every field is a string"),
    ({"checked": "2999-01-01"}, "in the future"),
    ({"repo": "--upload-pack=touch x"}, "https://github.com/"),
])
def test_a_wrong_entry_is_named(changes, problem):
    problems = sources.schema_problems([_entry("a"), _entry("b", **changes)])
    assert any(problem in p for p in problems), problems
    assert "needs exactly" in sources.schema_problems([{"name": "x"}])[0]


def test_a_cycle_is_a_schema_problem():
    problems = sources.schema_problems([_entry("a", needs=["b"]), _entry("b", needs=["a"])])
    assert any("need each other" in p for p in problems), problems


def test_an_empty_or_relative_xdg_cache_home_is_ignored(monkeypatch):
    for value in ("", "relative/dir"):
        monkeypatch.setenv("XDG_CACHE_HOME", value)
        assert sources._cache_root() == Path.home() / ".cache" / "mojo-anything" / "source"
    monkeypatch.setenv("XDG_CACHE_HOME", "/somewhere")
    assert sources._cache_root() == Path("/somewhere/mojo-anything/source")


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
    assert set(json.loads((out / "built.json").read_text())) == {"base", "top"}


def test_what_needs_a_source_rebuilt_in_an_earlier_run_is_rebuilt(tmp_path, two):
    matrix, base, _ = two
    cache = tmp_path / "cache"
    out = sources.fetch(matrix, "top", "1.3.0", cache_dir=cache)
    before = (out / "top.mojoc").stat().st_mtime_ns
    (base / "src" / "base" / "__init__.mojo").write_text("def twice(x: Int) -> Int:\n    return x + x\n")
    _git(base, "commit", "-qam", "n")
    matrix["sources"][0]["commit"] = _git(base, "rev-parse", "HEAD")
    sources.fetch(matrix, "base", "1.3.0", cache_dir=cache)  # base alone, first
    sources.fetch(matrix, "top", "1.3.0", cache_dir=cache)
    assert (out / "top.mojoc").stat().st_mtime_ns != before


def test_a_failed_rebuild_leaves_no_older_build(tmp_path, two):
    matrix, base, _ = two
    cache = tmp_path / "cache"
    out = sources.fetch(matrix, "top", "1.3.0", cache_dir=cache)
    (base / "src" / "base" / "__init__.mojo").write_text("def thrice(x: Int) -> Int:\n    return 3 * x\n")  # top needs twice
    _git(base, "commit", "-qam", "n")
    matrix["sources"][0]["commit"] = _git(base, "rev-parse", "HEAD")
    with pytest.raises(SourceError, match="top does not build"):
        sources.fetch(matrix, "top", "1.3.0", cache_dir=cache)
    assert not (out / "top.mojoc").exists() and "top" not in json.loads((out / "built.json").read_text())


def test_a_missing_need_fails_even_when_it_was_built_before(tmp_path, two):
    matrix, _, _ = two
    cache = tmp_path / "cache"
    sources.fetch(matrix, "base", "1.3.0", cache_dir=cache)  # base.mojoc is in the folder
    matrix["sources"][1]["needs"] = []
    with pytest.raises(SourceError, match="top does not build"):
        sources.fetch(matrix, "top", "1.3.0", cache_dir=cache)
    assert not (cache / "build" / "1.3.0" / "top.mojoc").exists()


def test_a_broken_cache_is_fetched_and_built_again(tmp_path, two):
    matrix, _, _ = two
    cache = tmp_path / "cache"
    out = sources.fetch(matrix, "base", "1.3.0", cache_dir=cache)
    tree = next(cache.glob("base-*/tree"))
    shutil.rmtree(tree / ".git")
    (tree / ".git").mkdir()  # an interrupted fetch: a repository with no HEAD
    (out / "built.json").write_text("{trunc")
    assert sources.fetch(matrix, "base", "1.3.0", cache_dir=cache) == out
    assert "base" in json.loads((out / "built.json").read_text())


def test_a_matrix_that_is_not_well_formed_fetches_nothing(tmp_path):
    entry = _entry("x", repo="--upload-pack=touch " + str(tmp_path / "ran"))
    with pytest.raises(SourceError, match="not well formed"):
        sources.fetch({"mojo": "1.3", "sources": [entry]}, "x", "1.3.0", cache_dir=tmp_path / "c")
    assert not (tmp_path / "ran").exists() and not (tmp_path / "c").exists()


@pytest.mark.parametrize(("files", "why"), [
    ({"LICENSE": "GNU GENERAL PUBLIC LICENSE\nVersion 3\n"}, "is not the MIT license"),
    ({"LICENSE": "MIT License\n\nThis program is under the GNU GENERAL PUBLIC LICENSE.\n"}, "is not the MIT license"),
    ({"LICENSE": MIT + "\nAlso under the GNU General Public License.\n"}, "names 'GNU GENERAL PUBLIC LICENSE'"),
    ({"LICENSE": MIT, "COPYING": "GNU GENERAL PUBLIC LICENSE\nVersion 3\n"}, "COPYING"),
    ({"LICENSE": MIT, "LICENSE-GPL": "GNU GENERAL PUBLIC LICENSE\nVersion 3\n"}, "LICENSE-GPL"),
])
def test_a_license_that_is_not_the_named_one_is_refused(tmp_path, files, why):
    repo, commit = _repo(tmp_path, "lic", {**files, "x/__init__.mojo": ""})
    with pytest.raises(SourceError, match=why):
        sources.fetch({"mojo": "1.3", "sources": [_local("x", repo, commit, package="x")]}, "x", "1.3.0", cache_dir=tmp_path / "c")


def test_the_usual_mit_layouts_pass_and_a_linked_license_does_not(tmp_path):
    body = "Copyright (c) 2026 Someone\n\nPermission is hereby granted, free of charge, to any person ...\n"
    for i, text in enumerate(("The MIT License (MIT)\n\n" + body, body)):
        repo, commit = _repo(tmp_path, f"ok{i}", {"LICENSE": text, "x/__init__.mojo": ""})
        assert sources.check_license(_local("x", repo, commit), sources.checkout(_local("x", repo, commit), tmp_path / f"c{i}"))
    outside = tmp_path / "MIT.txt"
    outside.write_text(MIT)
    repo = tmp_path / "repos" / "linked"
    (repo / "x").mkdir(parents=True)
    (repo / "x" / "__init__.mojo").write_text("")
    (repo / "LICENSE").symlink_to(outside)
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "m")
    entry = _local("x", repo, _git(repo, "rev-parse", "HEAD"), package="x")
    with pytest.raises(SourceError, match="a link or not a file"):
        sources.fetch({"mojo": "1.3", "sources": [entry]}, "x", "1.3.0", cache_dir=tmp_path / "c")


def test_no_license_file_is_refused(tmp_path):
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
    # For the installed compiler (the nightly's too): `source --yes` builds with that one only.
    minor = capabilities.minor_of(capabilities.installed_compiler())
    full = capabilities.load("1.3") | {"mojo": minor, "sources": matrix["sources"]}
    (directory / f"mojo-{minor}.json").write_text(json.dumps(full))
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
    # A matrix for another compiler builds nothing.
    other = tmp_path / "other"
    other.mkdir()
    (other / "mojo-0.9.json").write_text(json.dumps(full | {"mojo": "0.9", "compiler": "0.9.0"}))
    assert capabilities.main(["--matrix-dir", str(other), "--version", "0.9", "source", "top", "--yes"]) == 2
    assert "these source builds are for Mojo 0.9" in capsys.readouterr().err


def _bridged(tmp_path, matrix, monkeypatch):
    """A unit whose port imports `top`, a source build, with the matrix that names it."""
    from mojo_anything import bridge
    # The matrix for any compiler (a nightly has none of its own), naming these sources.
    full = capabilities.load("1.3")
    monkeypatch.setattr(capabilities, "load", lambda *a, **k: full | {"sources": matrix["sources"]})
    unit = tmp_path / "quadunit.py"
    unit.write_text("def quad(x: int) -> int:\n    return 4 * x\n")
    out = tmp_path / "port"
    bridge.new(str(unit), out)
    (out / "port.mojo").write_text('from top import four_times\n\n\ndef quad(x: Int) raises -> Int:\n    """Original: quad(x: int) -> int."""\n    return four_times(x)\n')
    return bridge, out


def test_a_port_builds_against_the_source_builds_it_imports(tmp_path, two, monkeypatch):
    matrix, _, _ = two
    bridge, out = _bridged(tmp_path, matrix, monkeypatch)
    cache = tmp_path / "cache"
    # Not built yet: the user is asked, nothing is fetched.
    with pytest.raises(bridge.BridgeFailed, match=r"imports `top`.*`capabilities source top --yes`"):
        bridge.build(out, cache_dir=cache)
    assert not cache.exists()
    sources.fetch(matrix, "top", capabilities.installed_compiler(), cache_dir=cache)
    info = bridge.build(out, cache_dir=cache)
    assert sorted(info["built_from_source"]) == ["base", "top"] and info["built_from_source"]["top"]["commit"] == matrix["sources"][1]["commit"]
    run = subprocess.run([sys.executable, "-c", "import quadunit_port as m; print(m.quad(5))"], cwd=out, capture_output=True, text=True, timeout=120)
    assert run.stdout.strip() == "20", run.stdout + run.stderr
    assert bridge.check(out) is None


def test_a_source_build_of_another_commit_is_refused(tmp_path, two, monkeypatch):
    matrix, base, _ = two
    bridge, out = _bridged(tmp_path, matrix, monkeypatch)
    cache = tmp_path / "cache"
    sources.fetch(matrix, "top", capabilities.installed_compiler(), cache_dir=cache)
    (base / "src" / "base" / "__init__.mojo").write_text("def twice(x: Int) -> Int:\n    return x + x\n")
    _git(base, "commit", "-qam", "n")
    matrix["sources"][0]["commit"] = _git(base, "rev-parse", "HEAD")  # the matrix moved on; the cache did not
    with pytest.raises(bridge.BridgeFailed, match=r"imports `top`.*base is not built from the commit the matrix pins"):
        bridge.build(out, cache_dir=cache)

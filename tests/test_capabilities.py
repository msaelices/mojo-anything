"""The capability matrix: its shape, its probes against the installed compiler, and the package
resolution (offline, from small hand-made channel indexes)."""

import json
import shutil

import pytest

from mojo_anything import capabilities as caps

MATRIX = caps.MATRIX_DIR / "mojo-1.3.json"
MATRIX_12 = caps.MATRIX_DIR / "mojo-1.2.json"  # the fixture channels below are built around Mojo 1.2.0


def _record(name, version, depends=(), build="h0_0", build_number=0):
    return {"name": name, "version": version, "depends": list(depends), "build": build, "build_number": build_number}


def _repodata(*records):
    return {"packages.conda": {f"{r['name']}-{r['version']}-{r['build']}.conda": r for r in records}}


MODULAR = _repodata(
    _record("mojo-compiler", "1.1.0"), _record("mojo-compiler", "1.2.0"), _record("mojo-compiler", "0.25.4.0"),
    _record("max-core", "26.6.0", ["mojo-compiler ==1.1.0"]), _record("max-core", "26.7.0", ["mojo-compiler ==1.2.0"]),
    _record("max-core", "25.4.0", ["mojo-compiler ==0.25.4.0"]),
    _record("max", "26.7.0", ["max-core ==26.7.0"]), _record("max", "25.4.0", ["max-core ==25.4.0"]),
    _record("modular", "25.4.0", ["max ==25.4.0"]),
)
COMMUNITY = _repodata(
    _record("fresh", "1.0.0", ["mojo-compiler >=1.2.0,<1.3.0a0"]),
    _record("old", "0.1.0", ["mojo-compiler ==1.1.0"]),
    _record("old", "0.2.0", ["mojo-compiler 1.1.0.*"]),
    _record("via-max", "2.0.0", ["max >=26.7.0,<27.0a0"]),
    _record("via-modular", "1.0.0", ["modular 25.4.*"]),
    _record("needs-old", "1.0.0", ["mojo-compiler >=1.0.0,<2.0a0", "old >=0.1"]),
    _record("needs-fresh", "1.0.0", ["mojo-compiler >=1.0.0,<2.0a0", "modular-community::fresh ==1.0.0 h0_0"]),
    _record("older-ok", "1.0.0", ["mojo-compiler >=1.0.0,<2.0a0"]),
    _record("older-ok", "2.0.0", ["mojo-compiler >=1.1.0,<1.2.0a0"]),
    _record("bare", "1.0.0", ["mojo-compiler"]),
    _record("nothing", "1.0.0", ["python >=3.10"]),
)


def _index(repodata):
    records = {}
    caps.add_records(records, repodata)
    return records


@pytest.mark.parametrize("path", sorted(caps.MATRIX_DIR.glob("mojo-*.json")), ids=lambda p: p.stem)
def test_every_matrix_follows_the_schema(path):
    assert caps.schema_problems(json.loads(path.read_text())) == []


def test_the_matrix_for_mojo_1_3_is_well_formed():
    matrix = json.loads(MATRIX.read_text())
    assert caps.schema_problems(matrix) == []
    assert matrix["mojo"] == "1.3" and matrix["compiler"] == "1.3.0"
    statuses = {e["status"] for e in matrix["language"]}
    assert statuses == set(caps.LANGUAGE_STATUSES)  # some of each
    names = {e["name"] for e in matrix["packages"]["entries"]}
    assert len(names) > 50 and matrix["packages"]["compiler"] == "1.3.0"
    for entry in matrix["stdlib"]:  # a community package named for a module is one the channel has
        assert set(entry["community"]) <= names, entry["python"]
    for name in ("json", "re", "datetime", "hashlib"):  # the issue's examples of what is missing
        assert next(e for e in matrix["stdlib"] if e["python"] == name)["status"] == "missing"


def test_schema_problems_are_named():
    matrix = json.loads(MATRIX.read_text())
    matrix["language"][0]["status"] = "maybe"
    matrix["language"][1]["probes"] = []
    matrix["stdlib"][0]["probes"][0].pop("stdout")
    refused = next(p for e in matrix["language"] for p in e["probes"] if not p["builds"])
    refused.pop("line")
    crash = next(p for e in matrix["language"] for p in e["probes"] if p.get("crash"))
    crash["stdout"] = ""
    problems = caps.schema_problems(matrix)
    assert any("not one of" in p for p in problems) and any("no probes" in p for p in problems)
    assert sum("either its `stdout` or the message" in p for p in problems) == 2  # none, and both
    assert any("the `line` it is on" in p for p in problems)


def test_every_probe_holds_on_the_installed_compiler():
    compiler = caps.installed_compiler()
    if compiler is None or caps.minor_of(compiler) != "1.3":
        pytest.skip(f"the matrix is for Mojo 1.3; installed: {compiler}")
    matrix = caps.load(compiler)
    total, failures = caps.check(matrix)
    assert total == sum(len(e["probes"]) for e in matrix["language"] + matrix["stdlib"])
    assert failures == [], "\n".join(f"{n} probe {i}: {why}" for n, i, why in failures)


def test_a_probe_that_does_not_do_what_it_claims_is_reported():
    main = ["def main() raises:", "    print(7 // 2)"]
    assert caps.run_probe({"code": main, "builds": True, "stdout": "3"}) is None
    assert "printed '3'" in caps.run_probe({"code": main, "builds": True, "stdout": "3.5"})
    assert "it builds" in caps.run_probe({"code": main, "builds": False, "error": "anything", "line": 2})
    assert "did not crash" in caps.run_probe({"code": main, "builds": True, "crash": "out of bounds"})
    refused = ["def main() raises:", "    var x = 1", '    x = "a"']
    assert caps.run_probe({"code": refused, "builds": False, "error": "cannot implicitly convert", "line": 3}) is None
    assert "not with" in caps.run_probe({"code": refused, "builds": False, "error": "some other error", "line": 3})
    assert "not on line 2" in caps.run_probe({"code": refused, "builds": False, "error": "cannot implicitly convert", "line": 2})
    assert caps.run_probe({"code": refused, "builds": True, "stdout": ""}).startswith("refused")
    # An unrelated slip on the claimed line does not stand in for the claimed error elsewhere.
    two = ["struct P:", '    var y: Int', "", "    def __init__(out self):", '        self.y = "slip"', "", "    @property",
           "    def double(self) -> Int:", "        return self.y * 2", "", "", "def main() raises:", "    print(P().y)"]
    assert caps.run_probe({"code": two, "builds": False, "error": "use of unknown declaration 'property'", "line": 7}) is None
    assert "but not with" in caps.run_probe({"code": two, "builds": False, "error": "use of unknown declaration 'property'", "line": 5})
    # Nor does a note that merely points at the claimed line ("function declared here").
    called = ["def main() raises:", '    print(f("x"))', "", "", "", "def f(a: Int) -> Int:", "    return a"]
    assert caps.run_probe({"code": called, "builds": False, "error": "cannot be converted", "line": 2}) is None
    assert "not on line 6" in caps.run_probe({"code": called, "builds": False, "error": "cannot be converted", "line": 6})
    # A crash is a signal with its message; an exit code the program chose is not one.
    exits = ["from std.sys import exit", "", "", "def main() raises:", "    exit(255)"]
    assert "did not crash (exit 255)" in caps.run_probe({"code": exits, "builds": True, "crash": "out of bounds"})
    crash = ["def main() raises:", "    var xs: List[Int] = [1]", "    var i = 3", "    print(xs[i])"]
    assert caps.run_probe({"code": crash, "builds": True, "crash": "out of bounds"}) is None
    assert "without 'some message'" in caps.run_probe({"code": crash, "builds": True, "crash": "some message"})


def test_compiler_output_splits_into_diagnostics():
    out = "a.mojo:1:1: error: function instantiation failed\na.mojo:3:5: note: here\nconstraint failed: X\na.mojo:9:1: error: Y\n"
    out = out.replace("note: here", "note: call expansion failed") + "a.mojo:7:1: note: function declared here\n"
    (first, text), (second, _) = caps.diagnostics("warmup\n" + out)
    assert first == ["a.mojo:1:1", "a.mojo:3:5"] and "constraint failed: X" in text  # a failed instantiation blames the call
    assert second == ["a.mojo:9:1"]  # a note that points elsewhere is not blamed


@pytest.mark.parametrize(("spec", "version", "ok"), [
    (">=1.2.0,<1.3.0a0", "1.2.0", True), (">=1.2.0,<1.3.0a0", "1.3.0", False),
    ("==1.2.0", "1.2.0", True), ("==1.2.0", "1.2.1", False), ("1.2.0.*", "1.2.0", True), ("1.2.0.*", "1.2.10", False),
    ("0.26.1.*", "0.26.1.0", True), (">=1.0.0b1", "1.2.0", True), (">=1.0.0,<2.0a0", "1.2.0", True), (">=1.1.0,<1.2.0a0", "1.2.0", False),
    ("", "1.2.0", True), ("1.1.0|1.2.0", "1.2.0", True), ("!=1.2.0", "1.2.0", False), ("1.2", "1.2.0", True), ("1.2", "1.20.0", False),
    (">=1.2.*", "1.2.0", True), (">=1.2.*", "1.1.0", False), ("~=1.2.0", "1.2.0.1", True), ("~=1.2.0", "1.3.0", False),
])
def test_conda_version_constraints(spec, version, ok):
    assert caps.spec_matches(spec, version) is ok


def test_split_dependency_drops_channel_and_build():
    assert caps.split_dependency("modular-community::mojo-snappy ==0.2.0 hb0f4dca_0") == ("mojo-snappy", "==0.2.0")
    assert caps.split_dependency("mojo-compiler") == ("mojo-compiler", "")


BUILT_WITH = {"old-built": ["1.1.0"], "source-only": []}  # what the fake inspection reads; by default the compiler asked


def _inspect(compiler):
    return lambda record: BUILT_WITH.get(record["name"], [compiler])


def test_packages_resolve_against_the_compiler():
    community = _index(COMMUNITY)
    caps.add_records(community, _repodata(
        _record("old-built", "1.0.0", ["mojo-compiler >=1.0.0,<2.0a0"]),  # pins admit 1.2, built by 1.1: refused at import
        _record("source-only", "1.0.0", ["mojo-compiler >=1.0.0,<2.0a0"]),
        _record("on-unpinned", "1.0.0", ["mojo-compiler >=1.0.0,<2.0a0", "bare"]),
        _record("cycle-a", "1.0.0", ["mojo-compiler ==1.2.0", "cycle-b"]), _record("cycle-b", "1.0.0", ["mojo-compiler ==1.2.0", "cycle-a"]),
    ))
    entries = {e["name"]: e for e in caps.resolve_packages(community, _index(MODULAR), "1.2.0", inspect=_inspect("1.2.0"))}
    assert entries["fresh"]["status"] == "imports" and entries["fresh"]["imports"] == "1.0.0"
    assert entries["old"]["status"] == "lags" and entries["old"]["latest"] == "0.2.0" and "needs mojo-compiler 1.1.0.*" in entries["old"]["why"]
    assert entries["via-max"]["status"] == "imports"  # max 26.7 -> max-core 26.7 -> mojo-compiler 1.2.0
    assert entries["via-modular"]["status"] == "lags"  # modular 25.4 -> ... -> mojo-compiler 0.25.4
    assert entries["needs-old"]["status"] == "lags" and "needs old" in entries["needs-old"]["why"]
    assert entries["needs-fresh"]["status"] == "imports"  # channel prefix and build string read
    assert entries["older-ok"]["status"] == "imports" and entries["older-ok"]["imports"] == "1.0.0"
    assert entries["old-built"]["status"] == "lags" and "precompiled by Mojo 1.1.0" in entries["old-built"]["why"]
    assert entries["source-only"]["status"] == "unknown" and "no precompiled Mojo" in entries["source-only"]["why"]
    assert entries["bare"]["status"] == "unknown" and entries["nothing"]["status"] == "unknown"
    assert entries["on-unpinned"]["status"] == "unknown" and "needs bare" in entries["on-unpinned"]["why"]  # unknown carries up
    assert entries["cycle-a"]["status"] == "unknown" and entries["cycle-b"]["status"] == "unknown"  # not a memoized `lags`
    # The same channel with the previous compiler.
    before = {e["name"]: e for e in caps.resolve_packages(community, _index(MODULAR), "1.1.0", inspect=_inspect("1.1.0"))}
    assert before["old"]["status"] == "imports" and before["fresh"]["status"] == "lags" and before["older-ok"]["imports"] == "2.0.0"
    assert before["old-built"]["status"] == "imports"


def test_the_compiler_that_built_a_package_is_read_from_its_files(tmp_path):
    import hashlib
    import io
    import tarfile
    import zipfile

    import zstandard

    assert caps.precompiled_version(bytes.fromhex("4d504b47022e2e2e01020000001a0700")) == "1.2.0"
    assert caps.precompiled_version(bytes.fromhex("4d504b47022e2e2e01030000") + b".dev2026120205\0rest") == "1.3.0.dev2026120205"
    assert caps.precompiled_version(b"not a package") is None
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w") as tar:
        for name, data in (("lib/mojo/pkg.mojoc", bytes.fromhex("4d504b47022e2e2e01010000001a0600")), ("info/index.json", b"{}")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    conda = tmp_path / "pkg-1.0.0-h0_0.conda"
    with zipfile.ZipFile(conda, "w") as archive:
        archive.writestr("pkg-pkg-1.0.0-h0_0.tar.zst", zstandard.ZstdCompressor().compress(payload.getvalue()))
    cache = tmp_path / "cache"
    cache.mkdir()
    shutil.copy(conda, cache / conda.name)  # already downloaded: nothing fetched
    record = {"_url": f"https://example.invalid/linux-64/{conda.name}", "sha256": hashlib.sha256(conda.read_bytes()).hexdigest()}
    assert caps.built_with(record, cache_dir=cache) == ["1.1.0"]
    assert caps.built_with({"_url": None}) is None


def test_cli_reports_lagging_packages_and_writes_them(tmp_path, capsys, monkeypatch):
    directory = tmp_path / "matrices"
    directory.mkdir()
    shutil.copy(MATRIX_12, directory / MATRIX_12.name)
    community, modular = tmp_path / "community.json", tmp_path / "modular.json"
    community.write_text(json.dumps(COMMUNITY))
    modular.write_text(json.dumps(MODULAR))
    docs = tmp_path / "capabilities.md"
    shutil.copy(caps.DOCS, docs)
    args = ["--matrix-dir", str(directory), "--docs", str(docs), "--version", "1.2.0", "packages", "--community-index", str(community), "--modular-index", str(modular)]
    assert caps.main(args) == 0
    out = capsys.readouterr().out
    # Saved indexes give no file to inspect: what the pins admit stays unknown, what they refuse lags.
    assert out.startswith("packages: 9 in the community channel; with Mojo 1.2.0, 0 import, 3 lag it, 6 unknown"), out
    assert "  old 0.2.0: needs mojo-compiler 1.1.0.*" in out and "the build was not inspected" in out
    # Writing needs the live channels: saved indexes leave every admitted package unknown.
    assert caps.main(args + ["--write"]) == 2
    assert "--write needs the live channels" in capsys.readouterr().err
    indexes = {caps.COMMUNITY_CHANNEL: community, caps.MODULAR_CHANNEL: modular}
    monkeypatch.setattr(caps, "fetch_index", lambda channel: caps.read_index([indexes[channel]]))
    assert caps.main(args[:7] + ["--write"]) == 0
    written = json.loads((directory / MATRIX_12.name).read_text())["packages"]
    assert {e["name"] for e in written["entries"]} == {"fresh", "old", "via-max", "via-modular", "needs-old", "needs-fresh", "older-ok", "bare", "nothing"}
    assert written["compiler"] == "1.2.0" and written["fetched"]
    assert "| `re` | `mojo-regex` | not in the channel |" in docs.read_text()  # the copy's table follows the snapshot


def test_a_version_without_a_matrix_says_how_to_make_one(tmp_path, capsys):
    with pytest.raises(caps.CapabilityError, match="no capability matrix for Mojo 1.9.*copy the newest"):
        caps.load("1.9.0")
    assert caps.main(["--version", "1.9.0"]) == 2
    assert "known: 1.2" in capsys.readouterr().err


def test_the_summary_names_each_status():
    text = caps.summary(caps.load("1.2.0"))
    assert "unsupported (" in text and "trap (" in text and "Python modules, missing (" in text and "lag it" in text


def test_only_the_packages_asked_for_get_entries_and_their_dependencies_still_count():
    entries = caps.resolve_packages(_index(COMMUNITY), _index(MODULAR), "1.2.0", inspect=_inspect("1.2.0"), only={"needs-old", "fresh"})
    assert {e["name"]: e["status"] for e in entries} == {"fresh": "imports", "needs-old": "lags"}  # old judged, not listed


def test_the_docs_table_follows_the_snapshot():
    matrix = caps.newest_matrix()
    text = caps.DOCS.read_text()
    assert f"{caps.TABLE_START}\n{caps.packages_table(matrix)}\n{caps.TABLE_END}" in text, "stale: run `capabilities table --write`"
    assert "| `re` | `mojo-regex` | lags |" in caps.packages_table(matrix)


def test_the_docs_table_is_never_written_from_other_matrices_without_docs(tmp_path, capsys):
    directory = tmp_path / "matrices"
    directory.mkdir()
    shutil.copy(MATRIX, directory / MATRIX.name)
    (directory / "mojo-notes.json").write_text("{}")  # not a matrix: skipped
    assert caps.main(["--matrix-dir", str(directory), "table", "--write"]) == 2
    assert "pass --docs" in capsys.readouterr().err
    assert caps.main(["--matrix-dir", str(directory), "table"]) == 0 and "| `re` |" in capsys.readouterr().out


def test_the_docs_table_is_written_between_its_markers_once(tmp_path):
    docs = tmp_path / "doc.md"
    docs.write_text(f"before\n{caps.TABLE_START}\nold\n{caps.TABLE_END}\nafter\n")
    matrix = caps.load("1.2.0")
    assert caps.write_table(matrix, docs) and not caps.write_table(matrix, docs)
    text = docs.read_text()
    assert text.startswith("before\n") and text.endswith("after\n") and "old" not in text.split(caps.TABLE_START)[1]
    docs.write_text("no markers\n")
    with pytest.raises(caps.CapabilityError, match="no packages table markers"):
        caps.write_table(matrix, docs)


@pytest.mark.parametrize(("fetched", "age"), [("2026-12-04", 20), (None, None), ("", None), ("2027-01-01", 0)])
def test_the_snapshot_age_is_counted_in_days(fetched, age):
    from datetime import date

    assert caps.snapshot_age({"packages": {"fetched": fetched}}, date(2026, 12, 24)) == age


def test_a_snapshot_date_that_is_not_one_is_named():
    with pytest.raises(caps.CapabilityError, match="not a date"):
        caps.snapshot_age({"mojo": "1.2", "packages": {"fetched": "Dec 4"}})
    assert any("not a date" in p for p in caps.schema_problems({**caps.load("1.2.0"), "packages": {"fetched": "Dec 4"}}))


def test_live_packages_replace_the_stored_statuses_of_those_asked(monkeypatch):
    matrix = caps.load("1.2.0")
    monkeypatch.setattr(caps, "fetch_index", lambda channel: {})
    monkeypatch.setattr(caps, "resolve_packages", lambda community, modular, compiler, only: [
        {"name": n, "latest": "9", "latest_needs": [], "status": "imports", "imports": "9", "why": ""} for n in sorted(only)])
    live = caps.live_packages(matrix, {"mojo-regex"})
    statuses = {e["name"]: e["status"] for e in live["packages"]["entries"]}
    assert statuses["mojo-regex"] == "imports" and statuses["emberjson"] == "lags"  # the rest as stored
    assert live["packages"]["live"] == ["mojo-regex"] and matrix["packages"].get("live") is None  # the stored matrix untouched
    # One the channel no longer has is not kept with its old status.
    monkeypatch.setattr(caps, "resolve_packages", lambda community, modular, compiler, only: [])
    gone = caps.live_packages(matrix, {"mojo_csv"})
    assert "mojo_csv" not in {e["name"] for e in gone["packages"]["entries"]}

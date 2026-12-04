"""The capability matrix: its shape, its probes against the installed compiler, and the package
resolution (offline, from small hand-made channel indexes)."""

import json
import shutil

import pytest

from mojo_anything import capabilities as caps

MATRIX = caps.MATRIX_DIR / "mojo-1.2.json"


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


def test_the_matrix_for_mojo_1_2_is_well_formed():
    matrix = json.loads(MATRIX.read_text())
    assert caps.schema_problems(matrix) == []
    assert matrix["mojo"] == "1.2" and matrix["compiler"] == "1.2.0"
    statuses = {e["status"] for e in matrix["language"]}
    assert statuses == set(caps.LANGUAGE_STATUSES)  # some of each
    names = {e["name"] for e in matrix["packages"]["entries"]}
    assert len(names) > 50 and matrix["packages"]["compiler"] == "1.2.0"
    for entry in matrix["stdlib"]:  # a community package named for a module is one the channel has
        assert set(entry["community"]) <= names, entry["python"]
    for name in ("json", "re", "datetime", "hashlib"):  # the issue's examples of what is missing
        assert next(e for e in matrix["stdlib"] if e["python"] == name)["status"] == "missing"


def test_schema_problems_are_named():
    matrix = json.loads(MATRIX.read_text())
    matrix["language"][0]["status"] = "maybe"
    matrix["language"][1]["probes"] = []
    matrix["stdlib"][0]["probes"][0].pop("stdout")
    problems = caps.schema_problems(matrix)
    assert any("not one of" in p for p in problems) and any("no probes" in p for p in problems)
    assert any("states its `stdout`" in p for p in problems)


def test_every_probe_holds_on_the_installed_compiler():
    compiler = caps.installed_compiler()
    if compiler is None or caps.minor_of(compiler) != "1.2":
        pytest.skip(f"the matrix is for Mojo 1.2; installed: {compiler}")
    matrix = caps.load(compiler)
    total, failures = caps.check(matrix)
    assert total == sum(len(e["probes"]) for e in matrix["language"] + matrix["stdlib"])
    assert failures == [], "\n".join(f"{n} probe {i}: {why}" for n, i, why in failures)


def test_a_probe_that_does_not_do_what_it_claims_is_reported():
    main = ["def main() raises:", "    print(7 // 2)"]
    assert caps.run_probe({"code": main, "builds": True, "stdout": "3"}) is None
    assert "printed '3'" in caps.run_probe({"code": main, "builds": True, "stdout": "3.5"})
    assert "it builds" in caps.run_probe({"code": main, "builds": False, "error": "anything"})
    assert "did not crash" in caps.run_probe({"code": main, "builds": True, "crash": True})
    refused = ["def main() raises:", "    var x = 1", '    x = "a"']
    assert caps.run_probe({"code": refused, "builds": False, "error": "cannot implicitly convert"}) is None
    assert "not with" in caps.run_probe({"code": refused, "builds": False, "error": "some other error"})
    assert caps.run_probe({"code": refused, "builds": True, "stdout": ""}).startswith("refused")


@pytest.mark.parametrize(("spec", "version", "ok"), [
    (">=1.2.0,<1.3.0a0", "1.2.0", True), (">=1.2.0,<1.3.0a0", "1.3.0", False),
    ("==1.2.0", "1.2.0", True), ("==1.2.0", "1.2.1", False), ("1.2.0.*", "1.2.0", True), ("1.2.0.*", "1.2.10", False),
    ("0.26.1.*", "0.26.1.0", True), (">=1.0.0b1", "1.2.0", True), (">=1.0.0,<2.0a0", "1.2.0", True), (">=1.1.0,<1.2.0a0", "1.2.0", False),
    ("", "1.2.0", True), ("1.1.0|1.2.0", "1.2.0", True), ("!=1.2.0", "1.2.0", False), ("1.2", "1.2.0", True), ("1.2", "1.20.0", False),
])
def test_conda_version_constraints(spec, version, ok):
    assert caps.spec_matches(spec, version) is ok


def test_split_dependency_drops_channel_and_build():
    assert caps.split_dependency("modular-community::mojo-snappy ==0.2.0 hb0f4dca_0") == ("mojo-snappy", "==0.2.0")
    assert caps.split_dependency("mojo-compiler") == ("mojo-compiler", "")


def test_packages_resolve_against_the_compiler():
    entries = {e["name"]: e for e in caps.resolve_packages(_index(COMMUNITY), _index(MODULAR), "1.2.0")}
    assert entries["fresh"]["status"] == "installs" and entries["fresh"]["installs"] == "1.0.0"
    assert entries["old"]["status"] == "lags" and entries["old"]["latest"] == "0.2.0" and entries["old"]["latest_needs"] == ["mojo-compiler 1.1.0.*"]
    assert entries["via-max"]["status"] == "installs"  # max 26.7 -> max-core 26.7 -> mojo-compiler 1.2.0
    assert entries["via-modular"]["status"] == "lags"  # modular 25.4 -> ... -> mojo-compiler 0.25.4
    assert entries["needs-old"]["status"] == "lags"  # its own pin admits 1.2, but every `old` lags
    assert entries["needs-fresh"]["status"] == "installs"  # channel prefix and build string read
    assert entries["older-ok"]["status"] == "installs" and entries["older-ok"]["installs"] == "1.0.0"
    assert entries["bare"]["status"] == "unpinned" and entries["nothing"]["status"] == "unpinned"
    # The same channel with the previous compiler.
    before = {e["name"]: e for e in caps.resolve_packages(_index(COMMUNITY), _index(MODULAR), "1.1.0")}
    assert before["old"]["status"] == "installs" and before["fresh"]["status"] == "lags" and before["older-ok"]["installs"] == "2.0.0"


def test_cli_reports_lagging_packages_and_writes_them(tmp_path, capsys):
    directory = tmp_path / "matrices"
    directory.mkdir()
    shutil.copy(MATRIX, directory / MATRIX.name)
    community, modular = tmp_path / "community.json", tmp_path / "modular.json"
    community.write_text(json.dumps(COMMUNITY))
    modular.write_text(json.dumps(MODULAR))
    args = ["--matrix-dir", str(directory), "--version", "1.2.0", "packages", "--community-index", str(community), "--modular-index", str(modular)]
    assert caps.main(args + ["--write"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("packages: 9 in the community channel; with mojo-compiler 1.2.0, 4 install, 3 lag it, 2 pin no compiler version")
    assert "  old 0.2.0: needs mojo-compiler 1.1.0.*" in out and "older-ok 1.0.0 (newest 2.0.0" in out
    written = json.loads((directory / MATRIX.name).read_text())["packages"]
    assert {e["name"] for e in written["entries"]} == {"fresh", "old", "via-max", "via-modular", "needs-old", "needs-fresh", "older-ok", "bare", "nothing"}
    assert written["compiler"] == "1.2.0" and written["fetched"]


def test_a_version_without_a_matrix_says_how_to_make_one(tmp_path, capsys):
    with pytest.raises(caps.CapabilityError, match="no capability matrix for Mojo 1.9.*copy the newest"):
        caps.load("1.9.0")
    assert caps.main(["--version", "1.9.0"]) == 2
    assert "known: 1.2" in capsys.readouterr().err


def test_the_summary_names_each_status():
    text = caps.summary(caps.load("1.2.0"))
    assert "unsupported (" in text and "trap (" in text and "Python modules, missing (" in text and "lag mojo-compiler 1.2.0" in text

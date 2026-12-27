import importlib.util
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("packages_changed", ROOT / "scripts" / "packages_changed.py")
packages_changed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(packages_changed)


def _snapshot(fetched, *entries, compiler="1.3.0"):
    return {"channel": "c", "compiler": compiler, "fetched": fetched, "entries": [dict(e) for e in entries]}


A = {"name": "a", "latest": "1.0", "status": "lags", "imports": None, "why": "old"}
B = {"name": "b", "latest": "2.0", "status": "imports", "imports": True, "why": ""}


def test_only_the_fetch_date_is_no_change():
    assert packages_changed.changes(_snapshot("2026-12-01", A, B), _snapshot("2026-12-08", B, A)) == []


def test_each_kind_of_change_is_named():
    after = _snapshot("2026-12-08", dict(A, status="imports", imports=True, why=""), dict(B, latest="2.1"),
                      {"name": "c", "latest": "0.1", "status": "unknown", "imports": None, "why": "?"})
    assert packages_changed.changes(_snapshot("2026-12-01", A, B), after) == ["c added (unknown)", "a lags -> imports, imports None -> True", "b latest 2.0 -> 2.1"]
    assert packages_changed.changes(_snapshot("x", A, B), _snapshot("y", A)) == ["b removed"]
    assert packages_changed.changes(_snapshot("x", A), _snapshot("y", dict(A, imports=False))) == ["a imports None -> False"]
    assert packages_changed.changes(_snapshot("x", A), _snapshot("y", dict(A, why="newer"))) == ["a changed (why)"]
    assert packages_changed.changes(_snapshot("x", A), _snapshot("y", dict(A, status="imports", latest="1.1"))) == ["a lags -> imports, latest 1.0 -> 1.1"]
    assert packages_changed.changes(_snapshot("x", A), _snapshot("y", A, compiler="1.4.0")) == ["compiler 1.3.0 -> 1.4.0"]
    assert packages_changed.changes(None, _snapshot("y", A)) == ["a added (lags)", "channel None -> c", "compiler None -> 1.3.0"]
    assert packages_changed.changes(_snapshot("x", A), None) == ["packages removed"] and packages_changed.changes(None, None) == []


def test_a_value_from_the_channel_never_spans_lines():
    assert packages_changed.changes(_snapshot("x", A), _snapshot("y", dict(A, latest="1\nchanged=true"))) == ["a latest 1.0 -> 1 changed=true"]


def _git(root, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True, capture_output=True)


def test_main_compares_the_working_tree_with_head(tmp_path, capsys):
    matrices = tmp_path / "mojo_anything" / "capabilities"
    matrices.mkdir(parents=True)
    path = matrices / "mojo-1.3.json"
    path.write_text(json.dumps({"mojo": "1.3", "packages": _snapshot("2026-12-01", A, B)}))
    (matrices / "mojo-1.2.json").write_text(json.dumps({"mojo": "1.2"}))  # no snapshot: nothing to say
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "m")
    path.write_text(json.dumps({"mojo": "1.3", "packages": _snapshot("2026-12-08", B, A)}))
    assert packages_changed.main(tmp_path) == 0 and capsys.readouterr().out == ""
    path.write_text(json.dumps({"mojo": "1.3", "packages": _snapshot("2026-12-08", dict(A, status="imports"), B)}))
    (matrices / "mojo-1.4.json").write_text(json.dumps({"mojo": "1.4", "packages": _snapshot("2026-12-08", B, compiler="1.4.0")}))
    packages_changed.main(tmp_path)
    assert capsys.readouterr().out.splitlines() == [
        "4 changes",
        "mojo-1.3: a lags -> imports", "mojo-1.4: b added (imports)", "mojo-1.4: channel None -> c", "mojo-1.4: compiler None -> 1.4.0"]

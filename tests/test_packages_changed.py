import importlib.util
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


def test_a_status_a_version_a_new_and_a_gone_package_are_changes():
    after = _snapshot("2026-12-08", dict(A, status="imports", imports=True, why=""), dict(B, latest="2.1"),
                      {"name": "c", "latest": "0.1", "status": "unknown", "imports": None, "why": "?"})
    assert packages_changed.changes(_snapshot("2026-12-01", A, B), after) == ["c added (unknown)", "a lags -> imports", "b 2.0 -> 2.1"]
    assert packages_changed.changes(_snapshot("2026-12-01", A, B), _snapshot("2026-12-08", A)) == ["b removed"]
    assert packages_changed.changes(_snapshot("x", A), _snapshot("y", A, compiler="1.4.0")) == ["compiler 1.3.0 -> 1.4.0"]
    assert packages_changed.changes(None, _snapshot("y", A)) == ["a added (lags)", "channel None -> c", "compiler None -> 1.3.0"]


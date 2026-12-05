"""verify: a recording made in another time zone or locale is trusted only if the original, run
again here, gives every recorded outcome (#78)."""

import pytest

from mojo_anything import verify
from mojo_anything.record import record


def _record_in(tz: str, unit_text: str, tmp_path, monkeypatch):
    unit = tmp_path / "unit.py"
    unit.write_text(unit_text)
    monkeypatch.setenv("TZ", tz)
    record(str(unit), tmp_path / "rec", count=20)
    return unit


def test_another_time_zone_is_fine_when_the_original_gives_the_same_results(tmp_path, monkeypatch):
    unit = _record_in("Asia/Tokyo", "def add(a: int, b: int) -> int:\n    return a + b\n", tmp_path, monkeypatch)
    monkeypatch.setenv("TZ", "UTC")
    got = verify.verify(tmp_path / "rec", str(unit))
    (note,) = got.notes
    assert "tz was 'Asia/Tokyo', is 'UTC'" in note and "gives all 20 recorded results" in note, note


def test_another_time_zone_is_stale_when_the_original_observes_it(tmp_path, monkeypatch):
    # The checks follow the project's code, not the stdlib: a local-time conversion is recorded.
    text = "import email.utils\n\n\ndef stamp(n: int) -> str:\n    return email.utils.formatdate(abs(n) % 86400, localtime=True)\n"
    unit = _record_in("Asia/Tokyo", text, tmp_path, monkeypatch)
    monkeypatch.setenv("TZ", "UTC")
    with pytest.raises(verify.Stale, match="gives other results here"):
        verify.verify(tmp_path / "rec", str(unit))


def test_a_locale_change_names_only_the_categories_that_differ():
    was = "LC_CTYPE=en_US.UTF-8;LC_NUMERIC=C;LC_TIME=C"
    now = "LC_CTYPE=C.UTF-8;LC_NUMERIC=C;LC_TIME=C"
    assert verify._changed("locale", was, now) == "locale was 'LC_CTYPE=en_US.UTF-8', is 'LC_CTYPE=C.UTF-8'"
    assert "tz" not in verify.ENV_FACTS and "python" in verify.ENV_FACTS  # a Python change still needs a new recording


def test_a_single_locale_name_is_compared_category_by_category():
    was = "LC_CTYPE=en_US.UTF-8;LC_NUMERIC=C"
    assert verify._changed("locale", was, "C") == "locale was 'LC_CTYPE=en_US.UTF-8', is 'LC_CTYPE=C'"
    assert verify._changed("locale", "C/UTF-8/C", "C/C/C") == "locale was 'C/UTF-8/C', is 'C/C/C'"  # macOS form: as is


def test_the_rerun_is_done_once_per_process(tmp_path, monkeypatch):
    unit = _record_in("Asia/Tokyo", "def add(a: int, b: int) -> int:\n    return a + b\n", tmp_path, monkeypatch)
    monkeypatch.setenv("TZ", "UTC")
    runs = []
    real = verify._rerun
    monkeypatch.setattr(verify, "_rerun", lambda *a: runs.append(1) or real(*a))
    verify.verify(tmp_path / "rec", str(unit))
    verify.verify(tmp_path / "rec", str(unit))
    assert len(runs) == 1

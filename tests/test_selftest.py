"""selftest: every planted wrong port is refused by the check meant to refuse it, and only
because of that check. Builds one port per row with mojo."""

import json

import pytest

from mojo_anything import bridge, diff, selftest
from mojo_anything.cases import Case, Recording
from mojo_anything.verify import Verified

ROWS = {row.name: row for row in selftest.ROWS}


@pytest.fixture(scope="module")
def work(tmp_path_factory):
    work = tmp_path_factory.mktemp("selftest")
    selftest.prepare(work, selftest.ROWS)
    return work


def test_every_row_is_refused_by_its_check(work):
    outcomes = {o.row: o for o in (selftest.run_row(work, row) for row in selftest.ROWS)}
    statuses = {name: o.status for name, o in outcomes.items()}
    expected = {name: ("known-gap" if row.gap else "ok") for name, row in ROWS.items()}
    assert statuses == expected, {n: (o.observed, o.detail) for n, o in outcomes.items() if o.status != expected[n]}
    assert not selftest.failed(list(outcomes.values()))


def _unchecked_verify(recording_dir, target, **_):
    """verify() with its checks removed: reads the recording as it is."""
    sidecar = json.loads((recording_dir / "recording.json").read_text())
    cases = [Case.from_json(json.loads(line)) for line in (recording_dir / "cases.jsonl").read_text().splitlines()]
    rec = Recording(cases=cases, fingerprint=sidecar["fingerprint"] or {"files": {}}, settings=sidecar["settings"], unit=sidecar["unit"])
    return Verified(rec, "planted", str(__import__("pathlib").Path(target).resolve()))


WITHOUT = [name for name, row in ROWS.items() if name != "correct" and not row.gap]


@pytest.mark.parametrize("name", WITHOUT)
def test_each_row_is_refused_only_because_of_its_check(work, monkeypatch, name):
    """Remove the row's check and the row must no longer be refused by it (rust-anything ran each
    new selftest row once without its check, to prove the row exercises it)."""
    row = ROWS[name]
    isolation = True
    if "stale-recording" in row.expect:
        monkeypatch.setattr(diff, "verify", _unchecked_verify)
    elif "stale-build" in row.expect:
        monkeypatch.setattr(bridge, "check", lambda *a, **k: None)
    elif "port refused" in row.expect:  # stopped by OS isolation
        isolation = False
    else:
        compare = diff.compare

        def without(expected, got, **kw):
            found = compare(expected, got, **kw)
            return None if found and selftest.checks_of(found[0]) & set(row.expect) else found

        monkeypatch.setattr(diff, "compare", without)
    outcome = selftest.run_row(work, row, isolation=isolation)
    assert outcome.status in ("FAIL", "unexpected"), (outcome.observed, outcome.detail)
    assert not set(row.expect) & set(outcome.observed)

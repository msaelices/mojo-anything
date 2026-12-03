"""selftest: every planted wrong port is refused by the check meant to refuse it, and only by
that check: with it deleted from a copy of the code, the port passes diff. Builds one port per
row with mojo."""

import json

import pytest

from mojo_anything import bridge, selftest

ROWS = {row.name: row for row in selftest.ROWS}


@pytest.fixture(scope="module")
def work(tmp_path_factory):
    work = tmp_path_factory.mktemp("selftest")
    selftest.prepare(work, selftest.ROWS)
    return work


def test_every_check_names_one_line_of_code_and_a_row_exercises_it():
    for check in selftest.CHECKS.values():
        if check.file:
            check.removed((selftest.PACKAGE / check.file).read_text())  # raises unless exactly once
    used = {name for row in selftest.ROWS for name in (*row.expect, *row.removed)}
    assert used == set(selftest.CHECKS)


def test_every_row_is_refused_by_its_check(work):
    outcomes = {o.row: o for o in (selftest.run_row(work, row) for row in selftest.ROWS)}
    expected = {name: ("known-gap" if row.gap else "ok") for name, row in ROWS.items()}
    assert {n: o.status for n, o in outcomes.items()} == expected, \
        {n: (o.observed, o.detail) for n, o in outcomes.items() if o.status != expected[n]}


@pytest.mark.parametrize("name", [name for name, row in ROWS.items() if row.expect])
def test_each_row_passes_diff_once_its_check_is_removed(work, name):
    """rust-anything: run each row once with its check removed, to prove the row exercises it."""
    outcome = selftest.run_without(work, ROWS[name])
    assert outcome.status == "ok", (outcome.observed, outcome.detail)


def test_a_wrong_port_that_passes_is_a_failure_and_a_refused_gap_is_unexpected(work, monkeypatch):
    # The off-by-one row judged as if its port were right: diff refuses it by `value`, so a row
    # expecting another check is `unexpected`, and a known gap that diff refuses is too.
    row = ROWS["off-by-one"]
    assert selftest.run_row(work, selftest.Row(row.name, ("stdout",), row.why, row.port)).status == "unexpected"
    assert selftest.run_row(work, selftest.Row(row.name, (), row.why, row.port, gap="#0")).status == "unexpected"
    # A known gap whose warning diff no longer gives fails.
    hard = ROWS["hard-coded-answers"]
    assert selftest.run_row(work, selftest.Row(hard.name, (), hard.why, hard.port, gap="#0", note="python_calls")).status == "FAIL"


def test_a_kept_folder_rebuilds_a_port_whose_row_changed(tmp_path, monkeypatch):
    rows = [ROWS["correct"], ROWS["off-by-one"]]
    selftest.prepare(tmp_path, rows)
    sha = json.loads((tmp_path / "ports" / "off-by-one" / bridge.BUILD_FILE).read_text())["extension_sha256"]
    fixed = selftest.Row("off-by-one", ("value",), "now right", {})
    monkeypatch.setitem(selftest.BY_NAME, "off-by-one", fixed)
    selftest.prepare(tmp_path, [ROWS["correct"], fixed])
    assert json.loads((tmp_path / "ports" / "off-by-one" / bridge.BUILD_FILE).read_text())["extension_sha256"] != sha
    assert selftest.run_row(tmp_path, fixed).status == "FAIL"  # the row's port is now right, and passes


def test_cli_exits_nonzero_when_a_row_fails(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(selftest, "ROWS", [ROWS["correct"]])
    assert selftest.main(["--keep", str(tmp_path)]) == 0
    right = selftest.Row("off-by-one", ("value",), "a wrong row: its port is right", {})
    monkeypatch.setattr(selftest, "ROWS", [ROWS["correct"], right])
    monkeypatch.setitem(selftest.BY_NAME, "off-by-one", right)
    assert selftest.main(["--keep", str(tmp_path)]) == 1
    assert "FAIL" in capsys.readouterr().out

"""Private, offline Somtoday changes. No real student, browser profile or external I/O."""
from __future__ import annotations

from datetime import datetime, timedelta, UTC
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

from eva.adapters.connectors import somtoday as source


NOW = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
CFG = {"principal": "fixture-pupil", "binding": "fixture-binding", "student": "Example pupil"}
OLD = {"subject": "Frans", "result": "6,8", "when": "8 december", "weight": "1x"}
NEW = {"subject": "Frans", "result": "8,3", "when": "10 december", "weight": "2x"}
AVG = {"subject": "Engels", "average": "7,9"}


def grades(*rows):
    return {"sections": ["grades"], "grades": list(rows)}


def poll(root, data, now=NOW, cfg=CFG):
    source.publish(root, cfg, data, now)
    payload = json.loads((root / "school.json").read_bytes())
    if "grades" in payload:
        assert payload["grades"] == data["grades"]
        assert payload["sections"] == data["sections"]
        assert source.fresh_grade_indices(root, cfg, payload, now) == payload["new_grade_indices"]
    return payload


def legacy(root):
    doc = dict(grades(OLD, AVG), source="Somtoday", status="ok", checked_at=NOW.isoformat(),
               login=None, selection=source.selection_digest(CFG), **CFG)
    file = root / "school.json"
    file.write_text(json.dumps(doc))
    file.chmod(0o600)
    return doc


def test_first_complete_snapshot_is_silent_and_old_format_supplies_the_baseline(tmp_path):
    previous = legacy(tmp_path)
    assert source.fresh_grade_indices(tmp_path, CFG, previous, NOW) == []
    data = grades(AVG, OLD, NEW)
    data["new_grade_indices"] = [0, 1, 2]
    assert poll(tmp_path, data)["new_grade_indices"] == [2]
    other = tmp_path / "empty"
    other.mkdir(mode=0o700)
    assert poll(other, data)["new_grade_indices"] == []


@pytest.mark.parametrize("interrupted", [
    {}, {"sections": ["lessons"], "lessons": [{"when": "morgen", "subject": "Frans"}]},
    grades(AVG), grades(), grades({"subject": "Frans", "result": "–"}),
])
def test_first_failed_or_partial_refresh_preserves_old_ids(tmp_path, interrupted):
    legacy(tmp_path)
    partial = poll(tmp_path, interrupted)
    assert not partial.get("new_grade_indices") and "6,8" not in repr(partial)
    assert poll(tmp_path, grades(NEW, OLD))["new_grade_indices"] == [0]
    poll(tmp_path, interrupted)
    assert poll(tmp_path, grades(NEW, OLD), NOW + timedelta(days=2))["new_grade_indices"] == []


def test_averages_and_placeholders_are_not_an_initial_individual_baseline(tmp_path):
    assert poll(tmp_path, grades(AVG))["new_grade_indices"] == []
    assert poll(tmp_path, grades(OLD, AVG))["new_grade_indices"] == []
    assert poll(tmp_path, grades(AVG, {"subject": "Duits", "result": "V"}))["new_grade_indices"] == [1]


def test_authoritative_individual_keeps_original_expiry_across_reorder_and_reread(tmp_path):
    poll(tmp_path, grades(OLD))
    first = NOW + timedelta(minutes=45)
    doc = poll(tmp_path, grades(NEW, OLD), first)
    assert doc["new_grade_indices"] == [0]
    later = first + timedelta(hours=23, minutes=55)
    doc = poll(tmp_path, grades(AVG, OLD, dict(NEW, weight="3x", average="8,1")), later)
    assert doc["new_grade_indices"] == [2]
    assert source.fresh_grade_indices(tmp_path, CFG, doc, later - timedelta(seconds=1)) == []
    expiry = first + timedelta(days=1)
    assert source.fresh_grade_indices(tmp_path, CFG, doc, expiry - timedelta(microseconds=1)) == [2]
    assert source.fresh_grade_indices(tmp_path, CFG, doc, expiry) == []
    assert poll(tmp_path, grades(NEW, OLD), expiry)["new_grade_indices"] == []


def test_corrections_duplicates_and_reappearing_rows_do_not_start_a_new_window(tmp_path):
    poll(tmp_path, grades(OLD, AVG))
    updated = dict(OLD, subject=" FRANS ", when="08 dec. 2026", result="9,9", weight="3", average="8,8")
    assert poll(tmp_path, grades(updated, AVG))["new_grade_indices"] == []
    assert poll(tmp_path, grades(NEW, OLD))["new_grade_indices"] == [0]
    assert poll(tmp_path, grades(dict(NEW, result="5,8"), OLD))["new_grade_indices"] == []
    assert poll(tmp_path, grades(OLD))["new_grade_indices"] == []
    assert poll(tmp_path, grades(NEW, OLD))["new_grade_indices"] == []
    third = dict(NEW, when="12 december")
    assert poll(tmp_path, grades(OLD, third, third))["new_grade_indices"] == []
    assert poll(tmp_path, grades(third, OLD))["new_grade_indices"] == []


@pytest.mark.parametrize("change", [
    {"student": "Other pupil"}, {"principal": "other-person"},
    {"binding": "new-binding"}, {"portal_name": "Different portal selection"},
])
def test_new_selection_must_establish_its_own_silent_baseline(tmp_path, change):
    poll(tmp_path, grades(OLD))
    doc = poll(tmp_path, grades(NEW, OLD))
    cfg = CFG | change
    assert source.fresh_grade_indices(tmp_path, cfg, doc, NOW) == []
    assert poll(tmp_path, grades(NEW, OLD, dict(NEW, when="13 december")), cfg=cfg)["new_grade_indices"] == []
    assert poll(tmp_path, grades(NEW, OLD))["new_grade_indices"] == []


def test_login_renewal_invalidates_a_pending_observation(tmp_path):
    poll(tmp_path, grades(OLD))
    doc = poll(tmp_path, grades(NEW, OLD))
    (tmp_path / "login-started").touch()
    assert source.fresh_grade_indices(tmp_path, CFG, doc, NOW) == []
    cfg = CFG | {"login": source.login_generation(tmp_path)}
    assert poll(tmp_path, grades(NEW, OLD, dict(NEW, when="13 december")), cfg=cfg)["new_grade_indices"] == []


def test_transient_parent_titles_disambiguate_without_entering_either_file(tmp_path, monkeypatch):
    monkeypatch.setattr(source, "student_visible", lambda page, student: True)
    page = Mock()
    titles = ["Verborgen toetsnaam A"]

    def visible(items, selectors):
        if len(selectors) == 2:
            return []
        return [["Frans", "6,8", "1x", f"8 december • {name}"] for name in titles]

    monkeypatch.setattr(source, "_visible_fields", visible)

    def capture():
        rows = source._results(page, CFG["student"])["grades"]
        assert rows == [OLD] * len(titles)
        return poll(tmp_path, grades(*rows))

    assert capture()["new_grade_indices"] == []
    titles[:] = ["Verborgen toetsnaam herzien"]
    assert capture()["new_grade_indices"] == []
    titles.insert(0, "Verborgen toetsnaam B")
    assert capture()["new_grade_indices"] == [0]
    titles.reverse()
    assert capture()["new_grade_indices"] == [1]
    history = tmp_path / source._HISTORY
    assert history.stat().st_mode & 0o777 == 0o600
    for private in [*CFG.values(), "Frans", "6,8", "8 december", "Verborgen toetsnaam"]:
        assert private not in history.read_text()
    assert "Verborgen toetsnaam" not in (tmp_path / "school.json").read_text()


@pytest.mark.parametrize("fault", ["truncated", "permissions", "symlink"])
def test_corrupt_or_untrusted_history_cannot_block_expiry_or_erase_safety(tmp_path, fault):
    poll(tmp_path, grades(OLD))
    history = tmp_path / source._HISTORY
    target = tmp_path / "sentinel"
    target.write_text("unchanged")
    if fault == "truncated":
        history.write_text("{")
    elif fault == "permissions":
        history.chmod(0o644)
    else:
        history.unlink()
        history.symlink_to(target)
    assert poll(tmp_path, grades(NEW, OLD))["new_grade_indices"] == []
    assert poll(tmp_path, {})["status"] == "unavailable"
    assert target.read_text() == "unchanged"


def test_read_helper_only_accepts_current_row_and_real_indices(tmp_path):
    poll(tmp_path, grades(OLD))
    doc = poll(tmp_path, grades(NEW, OLD))
    assert source.fresh_grade_indices(tmp_path, CFG, dict(doc, new_grade_indices=[False]), NOW) == []
    assert source.fresh_grade_indices(tmp_path, CFG, dict(doc, grades=[OLD, NEW]), NOW) == []
    poll(tmp_path, grades(OLD), NOW + timedelta(minutes=30))
    assert source.fresh_grade_indices(tmp_path, CFG, doc, NOW + timedelta(minutes=30)) == []


def test_standalone_reader_survives_restart_without_importing_the_project(tmp_path):
    poll(tmp_path, grades(OLD))
    args = [sys.executable, "-I", "-B", "-c", (
        "import runpy,sys,json,datetime,pathlib;"
        "m=runpy.run_path(sys.argv[1]);"
        "m['publish'](pathlib.Path('.'),json.loads(sys.argv[2]),json.loads(sys.argv[3]),"
        "datetime.datetime.fromisoformat(sys.argv[4]));"
        "assert 'eva' not in sys.modules"
    ), str(Path(source.__file__).resolve()), json.dumps(CFG), json.dumps(grades(NEW, OLD)), NOW.isoformat()]
    subprocess.run(args, cwd=tmp_path, check=True, timeout=10)
    doc = json.loads((tmp_path / "school.json").read_bytes())
    assert doc["new_grade_indices"] == [0]
    assert source.fresh_grade_indices(tmp_path, CFG, doc, NOW) == [0]


def test_date_column_disappearing_and_returning_never_creates_a_result(tmp_path):
    undated = {"subject": OLD["subject"], "result": OLD["result"]}
    poll(tmp_path, grades(undated))
    assert poll(tmp_path, grades(OLD))["new_grade_indices"] == []
    assert poll(tmp_path, grades(undated))["new_grade_indices"] == []
    assert poll(tmp_path, grades(NEW, OLD))["new_grade_indices"] == [0]


def test_an_old_snapshot_is_no_longer_eligible_after_an_outage(tmp_path):
    poll(tmp_path, grades(OLD))
    doc = poll(tmp_path, grades(NEW, OLD))
    assert source.fresh_grade_indices(tmp_path, CFG, doc, NOW) == [0]
    poll(tmp_path, {})
    assert source.fresh_grade_indices(tmp_path, CFG, doc, NOW) == []


def test_identical_repeated_results_are_not_assigned_to_the_wrong_row(tmp_path):
    poll(tmp_path, grades(OLD))
    assert poll(tmp_path, grades(OLD, dict(OLD, result="5,4")))["new_grade_indices"] == []
    assert poll(tmp_path, grades(dict(OLD, result="5,4"), OLD))["new_grade_indices"] == []


def test_isolated_browser_loads_installed_native_policy_without_project(tmp_path):
    module_path = source.engine().__file__
    assert module_path and source.__file__
    subprocess.run([sys.executable, "-I", "-B", "-c", (
        "import runpy,sys;"
        "paths=list(sys.path);"
        "m=runpy.run_path(sys.argv[2]);"
        "assert m['portal']('https://leerling.somtoday.nl/');"
        "assert m['table_records']('lessons',['Datum','Vak','Tijd'],[['1 mei','Engels','09:00']])"
        "==[dict(when='1 mei 09:00',subject='Engels')];"
        "assert 'eva' not in sys.modules and paths==sys.path"
    ), str(Path(module_path).resolve()), str(Path(source.__file__).resolve())],
        cwd=tmp_path, check=True, timeout=10)


def test_parent_averages_require_a_unique_subject_even_including_placeholder(monkeypatch):
    monkeypatch.setattr(source, "student_visible", lambda page, student: True)
    fields = iter([
        [["Frans", "6,8", None, None], ["Engels", "8", None, None], ["Engels", "7", None, None]],
        [["FRANS", "6,9"], ["Frans", "–"], ["engels", "7,5"], ["Duits", "7"]],
    ])
    monkeypatch.setattr(source, "_visible_fields", lambda *_: next(fields))
    assert source._results(Mock(), CFG["student"])["grades"] == [
        {"subject": "Frans", "result": "6,8"},
        {"subject": "Engels", "result": "8", "average": "7,5"},
        {"subject": "Engels", "result": "7", "average": "7,5"},
        {"subject": "Duits", "average": "7"},
    ]


def test_parent_switch_discards_all_previously_valid_sections(monkeypatch):
    page = Mock(url="https://leerling.somtoday.nl/")
    page.locator.return_value.count.return_value = 1
    visible = iter([True, False, True])
    monkeypatch.setattr(source, "student_visible", lambda *_: next(visible))
    monkeypatch.setattr(source, "_open_parent_tab", lambda *_: True)
    monkeypatch.setattr(source, "_calendar", lambda *_: {"lessons": [{"subject": "Engels", "when": "1 mei"}]})
    monkeypatch.setattr(source, "_results", lambda *_: {"grades": [OLD]})
    assert source.read_student(page, CFG) == {}

"""Offline regression cases for the working-card and skill projections."""
from unittest.mock import Mock

from eva.application.task_runtime import engine


def test_card_edits_bound_code_points_and_retain_original_on_rejection():
    doc = {"environment_and_active_jobs": [], "person_preferences": {"owner": ["private"]}}

    def edit(operation, text, match=""):
        return engine().working_edit(
            doc, operation, text, match, (2, 15), lambda s: "blocked" in s, "Ånn"
        )

    result = edit("vervang_hele_kaart", "- Meter: 1\r\n• 🐈")
    assert result["ok"] and result["used_chars"] == 12
    assert edit("voeg_toe_of_werk_bij", "Meter:   1234")["used_chars"] == 15
    assert not edit("voeg_toe_of_werk_bij", "Meter: 12345")["ok"]
    assert not edit("vervang_hele_kaart", "blocked")["ok"]
    assert doc["person_preferences"] == {"owner": ["private"], "person:nn": ["Meter: 1234", "🐈"]}
    assert edit("verwijder_regel", "", "METER")["items"] == ["🐈"]
    assert edit("verwijder_regel", "🐈")["ok"]
    assert doc["person_preferences"] == {"owner": ["private"]}


def test_prefix_selects_exact_person_before_scanning_cards():
    raw = {
        "environment_and_active_jobs": ["private"],
        "person_preferences": {"owner": ["owner only"], "person:a": [" 🍃 " * 120], "person:b": ["other"]},
    }
    prefix = engine().working_prefix(raw, "person:a", 12, 10)
    assert "Kaart 1" not in prefix and "other" not in prefix and "owner only" not in prefix
    assert len(prefix.split("  - ")[1]) == 240
    assert engine().working_prefix(raw, "person:c", 12, 10) == ""


def test_rank_skips_empty_reads_and_keeps_stable_ties():
    skip = frozenset(("voor", "het"))
    load = Mock()
    assert engine().working_rank("voor het", 2, skip, load, None) == []
    data = {
        key: {"skill_id": key, "triggers": ["temperatuur instellen"], "updated_at": stamp}
        for key, stamp in (("x", "2026"), ("y", "2024"), ("z", "2024"))
    }
    ranks = engine().working_rank("Taxi temperatuur instellen", 2, skip, load, data)
    assert [(score, row["skill_id"]) for score, row in ranks] == [(45, "y"), (45, "z")]
    load.assert_not_called()


def test_skill_fields_reject_unstored_trigger_and_bound_fallback_words():
    skip = frozenset(("voor",))

    def blocked(value):
        return value == "blocked"

    fields = engine().working_skill_fields
    assert fields("A", "B", "", "a", ["x"] * 10 + ["blocked"], False, skip, blocked) is None
    assert fields("Reset voor lamp", "", "# Keuken", "a", [], True, skip, blocked) == (
        "Reset voor lamp", "Keuken", ["reset", "lamp", "keuken"]
    )


def test_catalog_is_bounded_and_listing_does_not_alias_triggers():
    data = {
        str(n): {"skill_id": str(n), "title": f"Title {n}", "triggers": ["a", "b", "c", "d"]}
        for n in range(15)
    }
    catalog = engine().working_catalog(data)
    assert len(catalog.split(" ; ")) == 12
    assert catalog.startswith("0 (Title 0: a, b, c)")
    rows = engine().working_list(data)
    rows[0]["triggers"].clear()
    assert len(rows) == 15 and len(data["0"]["triggers"]) == 4

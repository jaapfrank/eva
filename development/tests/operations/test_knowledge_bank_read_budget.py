"""Measure the real knowledge-bank read paths on a synthetic local store."""
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path

from eva.operations.mcp_plugins import UniversalIntegrationHub, household_tools


def test_knowledge_bank_reads_once_with_stable_preview_limits(tmp_path: Path, monkeypatch):
    hub = UniversalIntegrationHub(tmp_path)
    epoch = datetime(2026, 1, 1, tzinfo=UTC)
    rows = {
        f"note_{i:04}": {
            "item_id": f"original_{i:04}", "title": f"Notitie {i}", "category": "huisinfo",
            "content": "gegevens " * 40 + ("unieke formulering" if i == 0 else ""),
            "updated_at": (epoch + timedelta(days=i % 80)).isoformat(),
        }
        for i in range(2500)
    }
    hub.knowledge_bank_file.write_text(json.dumps({"items": rows}), encoding="utf-8")
    calls = []
    actual = household_tools.read_private_json

    def track(path, *args, **kwargs):
        if path == hub.knowledge_bank_file:
            calls.append(path)
        return actual(path, *args, **kwargs)

    monkeypatch.setattr(household_tools, "read_private_json", track)
    expected_ids = sorted(rows, key=lambda key: rows[key]["updated_at"], reverse=True)
    previews = [{
        "item_id": key, "title": rows[key]["title"], "category": "huisinfo",
        "preview": rows[key]["content"][:180], "hindsight_synced": False,
        "updated_at": rows[key]["updated_at"],
    } for key in expected_ids[:64]]

    assert hub.handle_knowledge_bank_tool({"action": "zoeken", "query": " "}) == {
        "ok": True, "resultaten": previews[:8],
    }
    assert calls == [hub.knowledge_bank_file]

    assert hub.handle_knowledge_bank_tool({"action": "overzicht"}) == {
        "ok": True, "aantal": 64, "items": [{
            "item_id": row["item_id"], "titel": row["title"], "categorie": row["category"],
            "voorbeeld": row["preview"], "hindsight_synced": row["hindsight_synced"],
            "updated_at": row["updated_at"],
        } for row in previews],
    }
    assert calls == [hub.knowledge_bank_file] * 2

    found = hub.handle_knowledge_bank_tool({"action": "zoeken", "query": "unieke formulering"})
    assert found["resultaten"] == [{
        "item_id": "original_0000", "titel": "Notitie 0", "categorie": "huisinfo",
        "exacte_inhoud": rows["note_0000"]["content"], "updated_at": rows["note_0000"]["updated_at"],
    }]
    assert calls == [hub.knowledge_bank_file] * 3

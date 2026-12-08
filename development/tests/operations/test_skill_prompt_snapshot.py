"""One learned-skill index snapshot per admitted Core context build."""
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
from eva.application.conversation import ConversationTurn
from eva.bootstrap.camera_photo_runtime import CameraPhotoConversationActions
from eva.operations import hermes_working_memory as memory


def test_skill_catalog_and_matches_use_one_fresh_index_per_allowed_turn(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    store = memory.HermesWorkingMemoryStore(tmp_path)
    skills = {
        f"recept_{i:02}": {
            "skill_id": f"recept_{i:02}", "title": f"Keukenrecept nummer {i}",
            "triggers": ["koffiebonen malen"] if i == 0 else ["ovengerecht verwarmen"],
            "version": 1, "updated_at": f"{i:02}",
        }
        for i in range(64)
    }
    store._save_skills_index_unlocked(skills)
    (store.skills_dir / "recept_00.md").write_text("Weeg de koffiebonen af.", encoding="utf-8")
    actions = CameraPhotoConversationActions(
        lambda: SimpleNamespace(_dashboard_owner_principal_id="owner-test"),
        buffer_factory=lambda: CameraSnapshotRingBuffer(tmp_path / "camera-snapshots"),
    )
    index_reads: list[Path] = []
    markdown_reads: list[Path] = []
    original_index = memory.read_json_mtime_cached
    original_markdown = memory.read_text_mtime_cached

    def read_index(path):
        index_reads.append(path)
        return original_index(path)

    def read_markdown(path):
        markdown_reads.append(path)
        return original_markdown(path)

    monkeypatch.setattr(memory, "read_json_mtime_cached", read_index)
    monkeypatch.setattr(memory, "read_text_mtime_cached", read_markdown)

    def context(text: str, principal: str = "owner-test") -> tuple:
        return actions.active_context(ConversationTurn.private(
            tenant_id="tenant:test", installation_id="install:test", principal_id=principal,
            conversation_id="dashboard:owner", message_id="fixture", text=text,
            occurred_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        ))

    catalog_header = (
        "Zelfgeleerde on-demand Skills-bibliotheek (laad volledig stappenplan alleen wanneer nodig via "
        "`beheer_werkgeheugen_en_skills(actie='laad_skill', doel_of_skill_id=...)`): "
    )
    expected_catalog = catalog_header + " ; ".join(
        f"recept_{i:02} (Keukenrecept nummer {i}: ovengerecht verwarmen)" for i in range(63, 51, -1)
    )
    assert context("Kun je koffiebonen malen?") == (
        expected_catalog,
        "On-demand geladen eigen Skill 'Keukenrecept nummer 0' (`recept_00`, v1 — pas dit eerder bewezen recept direct toe):\n"
        "Weeg de koffiebonen af.",
    )
    assert index_reads == [store.skills_index_file]
    assert markdown_reads == [store.skills_dir / "recept_00.md"]

    assert context("Vraag over een fietsband") == (expected_catalog,)
    assert index_reads == [store.skills_index_file] * 2 and len(markdown_reads) == 1
    assert context("Kun je koffiebonen malen?", principal="not-admitted") == ()
    assert index_reads == [store.skills_index_file] * 2 and len(markdown_reads) == 1

    skills["recept_00"]["title"] = "Gewijzigde koffiehandleiding"
    skills["recept_00"]["version"] = 2
    store._save_skills_index_unlocked(skills)
    changed = context("Kun je koffiebonen malen?")
    assert changed[0] == expected_catalog
    assert "Gewijzigde koffiehandleiding" in changed[1] and "v2" in changed[1]
    assert index_reads == [store.skills_index_file] * 3 and len(markdown_reads) == 2

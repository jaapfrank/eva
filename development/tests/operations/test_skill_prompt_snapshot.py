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
        "On-demand geladen eigen Skill 'Keukenrecept nummer 0' (`recept_00`, v1 — controleer of de stappen passen en toegestaan zijn):\n"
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


def test_agentskills_skill_md_standard_dropin_discovery_and_security_106(tmp_path: Path) -> None:
    """Verify #106 open `agentskills.io` SKILL.md format, drop-in folder discovery, secret/symlink guards & sleep consolidation."""
    import os

    from eva.operations.sleep_time_consolidation import SleepTimeConsolidator

    store = memory.HermesWorkingMemoryStore(tmp_path)

    # 1. save_skill writes canonical learned-skills/<sid>/SKILL.md with valid YAML frontmatter & cleans legacy flat file
    legacy_path = store.skills_dir / "cv_ketel_reset.md"
    legacy_path.write_text("# Oude versie", encoding="utf-8")
    saved = store.save_skill(
        skill_id="cv_ketel_reset",
        title="CV-ketel resetten",
        triggers=["cv ketel reset", "verwarming storing"],
        summary="Reset de CV-ketel veilig in 3 stappen.",
        content_md="---\nname: old_frontmatter\n---\n\n1. Houd de R-knop 3 seconden ingedrukt.\n2. Wacht 60 seconden.",
    )
    assert saved["ok"] is True
    skill_md_path = store.skills_dir / "cv_ketel_reset" / "SKILL.md"
    assert skill_md_path.is_file()
    assert not legacy_path.exists()
    raw_saved = skill_md_path.read_text(encoding="utf-8")
    fm, body = memory.parse_skill_md_frontmatter(raw_saved)
    assert fm["name"] == "cv_ketel_reset"
    assert fm["title"] == "CV-ketel resetten"
    assert fm["description"] == "Reset de CV-ketel veilig in 3 stappen."
    assert fm["triggers"] == ["cv ketel reset", "verwarming storing"]
    assert fm["version"] == 1
    assert "old_frontmatter" not in body and "R-knop" in body

    # 2. Drop-in open-source SKILL.md folder is auto-discovered, searchable, and loadable without manual index entry
    dropin_dir = store.skills_dir / "open_meteo_weer"
    dropin_dir.mkdir(parents=True, exist_ok=True)
    (dropin_dir / "SKILL.md").write_text(
        "---\n"
        "name: open_meteo_weer\n"
        "description: Haal het actuele lokale weerbericht op via Open-Meteo zonder API-sleutel.\n"
        "triggers:\n"
        "  - open meteo\n"
        "  - weerbericht ophalen\n"
        "---\n\n"
        "# Open-Meteo Weer\nGebruik GET https://api.open-meteo.com/v1/forecast.\n",
        encoding="utf-8",
    )

    # 3. Drop-in SKILL.md with raw secret or oversized payload must be rejected fail-closed
    secret_dir = store.skills_dir / "leaked_secret_skill"
    secret_dir.mkdir(parents=True, exist_ok=True)
    (secret_dir / "SKILL.md").write_text(
        "---\nname: leaked_secret_skill\ndescription: Slechte skill\n---\n"
        "Token: ghp_" + ("A" * 24) + "\n",
        encoding="utf-8",
    )
    huge_dir = store.skills_dir / "oversized_skill"
    huge_dir.mkdir(parents=True, exist_ok=True)
    (huge_dir / "SKILL.md").write_text("---\nname: oversized_skill\n---\n" + ("x" * 9000), encoding="utf-8")

    # Symlinked SKILL.md must also be skipped fail-closed (POSIX)
    if os.name != "nt":
        outside = tmp_path / "outside.md"
        outside.write_text("---\nname: linked_skill\ndescription: outside\n---\nsecret", encoding="utf-8")
        sym_dir = store.skills_dir / "linked_skill"
        sym_dir.mkdir(parents=True, exist_ok=True)
        (sym_dir / "SKILL.md").symlink_to(outside)

    listed_ids = {s["skill_id"] for s in store.list_skills()}
    assert {"cv_ketel_reset", "open_meteo_weer"} <= listed_ids
    assert "leaked_secret_skill" not in listed_ids
    assert "oversized_skill" not in listed_ids
    assert "linked_skill" not in listed_ids

    matches = store.match_skills_for_text("Kun je het weerbericht ophalen via open meteo?")
    assert len(matches) == 1 and matches[0]["skill_id"] == "open_meteo_weer"
    assert "api.open-meteo.com" in matches[0]["content_md"]

    loaded = store.load_skill("open_meteo_weer")
    assert loaded["ok"] is True and "Open-Meteo Weer" in loaded["content_md"]

    # 4. SleepTimeConsolidator preserves SKILL.md folder skills while pruning true orphans
    idx_doc = memory.read_json_mtime_cached(store.skills_index_file)
    assert isinstance(idx_doc, dict)
    idx_doc["skills"]["orphan_missing_skill"] = {"skill_id": "orphan_missing_skill", "title": "Wees"}
    store._save_skills_index_unlocked(idx_doc["skills"])
    consolidator = SleepTimeConsolidator(tmp_path.parent)
    consolidator.mp_dir = tmp_path
    pruned = consolidator._consolidate_learned_skills()
    assert pruned == 1
    remaining = {s["skill_id"] for s in store.list_skills()}
    assert "cv_ketel_reset" in remaining and "orphan_missing_skill" not in remaining

    # 5. delete_skill cleans up SKILL.md and empty directory cleanly
    deleted = store.delete_skill("cv_ketel_reset")
    assert deleted["ok"] is True
    assert not skill_md_path.exists()
    assert not (store.skills_dir / "cv_ketel_reset").exists()


def test_agentskills_security_hardening_and_dropin_freshness_106(tmp_path: Path) -> None:
    """Verify #106 review hardening: YAML alias DoS, secret escapes, drop-in freshness, and symlink safety."""
    import os
    from eva.operations.sleep_time_consolidation import SleepTimeConsolidator

    store = memory.HermesWorkingMemoryStore(tmp_path)

    # 1. YAML anchor/alias DoS (Billion Laughs) must be rejected fail-closed
    yaml_bomb = (
        "---\n"
        "a: &a [x, x, x, x]\n"
        "b: &b [*a, *a, *a, *a]\n"
        "title: *b\n"
        "---\n"
        "# Veilige body\n"
    )
    fm_bomb, body_bomb = memory.parse_skill_md_frontmatter(yaml_bomb)
    assert fm_bomb == {}
    assert "Veilige body" in body_bomb

    # Non-string YAML frontmatter fields must not leak repr into catalog
    weird_dir = store.skills_dir / "weird_types"
    weird_dir.mkdir(parents=True, exist_ok=True)
    (weird_dir / "SKILL.md").write_text(
        "---\n"
        "title: {nested: dict}\n"
        "description: [1, 2, 3]\n"
        "triggers:\n"
        "  - {bad: map}\n"
        "  - geldig_trigger\n"
        "---\n"
        "# Veilige Titel\n",
        encoding="utf-8",
    )
    weird_rows = {s["skill_id"]: s for s in store.list_skills()}
    assert weird_rows["weird_types"]["title"] == "weird_types"
    assert weird_rows["weird_types"]["summary"] == "Veilige Titel"
    assert weird_rows["weird_types"]["triggers"] == ["geldig_trigger"]

    # Mutating returned triggers must not poison the drop-in cache
    weird_rows["weird_types"]["triggers"].append("mutated")
    assert store.list_skills()[0]["triggers"] == ["geldig_trigger"]

    # 2. Secret detection in save_skill (title/triggers) and YAML-escaped secret in drop-in frontmatter
    fake_tok = "ghp_" + "A" * 28
    assert store.save_skill(
        skill_id="sec_title",
        title=f"Token {fake_tok}",
        triggers=["ok"],
        summary="clean",
        content_md="clean body",
    )["ok"] is False
    assert store.save_skill(
        skill_id="sec_trig",
        title="Clean Title",
        triggers=[fake_tok],
        summary="clean",
        content_md="clean body",
    )["ok"] is False

    esc_dir = store.skills_dir / "escaped_secret_skill"
    esc_dir.mkdir(parents=True, exist_ok=True)
    (esc_dir / "SKILL.md").write_text(
        '---\nname: escaped_secret_skill\ndescription: "ghp_\\x41' + ("B" * 27) + '"\n---\n# Clean body\n',
        encoding="utf-8",
    )
    assert "escaped_secret_skill" not in {s["skill_id"] for s in store.list_skills()}

    # 3. Drop-in freshness across load_skill(bump_usage=True), edit v1->v2, and deletion
    drop_dir = store.skills_dir / "live_dropin"
    drop_dir.mkdir(parents=True, exist_ok=True)
    drop_md = drop_dir / "SKILL.md"
    drop_md.write_text(
        "---\nname: live_dropin\ntitle: Dropin v1\ndescription: Versie een\ntriggers:\n  - eerste_trigger\nversion: 1\n---\n# Body v1\n",
        encoding="utf-8",
    )
    # Saving an unrelated skill must NOT persist untouched drop-ins into learned-skills-index.json
    assert store.save_skill(
        skill_id="managed_skill",
        title="Beheerde Skill",
        triggers=["beheerd"],
        summary="Test",
        content_md="Stappen",
    )["ok"] is True
    persisted_raw = memory.read_json_mtime_cached(store.skills_index_file)
    assert isinstance(persisted_raw, dict)
    assert "live_dropin" not in persisted_raw["skills"]

    loaded = store.load_skill("live_dropin", bump_usage=True)
    assert loaded["ok"] is True and loaded["skill"]["usage_count"] == 1

    # Edit drop-in v1 -> v2; metadata & triggers must refresh while preserving usage_count
    drop_md.write_text(
        "---\nname: live_dropin\ntitle: Dropin v2\ndescription: Versie twee bijgewerkt\ntriggers:\n  - tweede_trigger\nversion: 2\n---\n# Body v2\n",
        encoding="utf-8",
    )
    refreshed = {s["skill_id"]: s for s in store.list_skills()}["live_dropin"]
    assert refreshed["title"] == "Dropin v2"
    assert refreshed["version"] == 2
    assert refreshed["usage_count"] == 1
    assert "tweede_trigger" in refreshed["triggers"]
    assert len(store.match_skills_for_text("Gebruik tweede_trigger alstublieft")) == 1

    # Delete drop-in folder; ghost entry must disappear immediately
    drop_md.unlink()
    drop_dir.rmdir()
    assert "live_dropin" not in {s["skill_id"] for s in store.list_skills()}

    # 4. SleepTimeConsolidator rejects invalid IDs ("", ".", trailing newline) even if learned-skills/SKILL.md exists
    (store.skills_dir / "SKILL.md").write_text("# rogue\n", encoding="utf-8")
    idx_doc = memory.read_json_mtime_cached(store.skills_index_file)
    assert isinstance(idx_doc, dict)
    idx_doc["skills"][""] = {"skill_id": "", "title": "Empty"}
    idx_doc["skills"]["."] = {"skill_id": ".", "title": "Dot"}
    idx_doc["skills"]["managed_skill\n"] = {"skill_id": "managed_skill\n", "title": "Newline"}
    store._save_skills_index_unlocked(idx_doc["skills"])
    consolidator = SleepTimeConsolidator(tmp_path.parent)
    consolidator.mp_dir = tmp_path
    # Prunes "", ".", "managed_skill\n" AND the deleted "live_dropin" usage entry (4 total)
    assert consolidator._consolidate_learned_skills() == 4
    cleaned_idx = memory.read_json_mtime_cached(store.skills_index_file)
    assert isinstance(cleaned_idx, dict)
    assert set(cleaned_idx["skills"].keys()) == {"managed_skill"}

    # 5. save_skill must return ok=False (not uncaught PermissionError) when SKILL.md is a symlink
    if os.name != "nt":
        outside = tmp_path / "target_outside.md"
        outside.write_text("outside", encoding="utf-8")
        sym_folder = store.skills_dir / "sym_target_skill"
        sym_folder.mkdir(parents=True, exist_ok=True)
        (sym_folder / "SKILL.md").symlink_to(outside)
        res = store.save_skill(
            skill_id="sym_target_skill",
            title="Symlink Test",
            triggers=["symlink"],
            summary="Should fail cleanly",
            content_md="Body",
        )
        assert res["ok"] is False
        assert outside.read_text(encoding="utf-8") == "outside"


def test_card_snapshot_refreshes_after_atomic_replacement_with_preserved_mtime(tmp_path: Path) -> None:
    import os

    path = tmp_path / "cards.json"
    path.write_text('{"person_preferences":{"owner":["old"]}}', encoding="utf-8")
    initial = path.stat()
    assert memory.read_json_mtime_cached(path) == {"person_preferences": {"owner": ["old"]}}
    replacement = tmp_path / "replacement.json"
    replacement.write_text('{"person_preferences":{"owner":["new"]}}', encoding="utf-8")
    os.utime(replacement, ns=(initial.st_atime_ns, initial.st_mtime_ns))
    replacement.replace(path)
    assert path.stat().st_size == initial.st_size
    assert path.stat().st_mtime_ns == initial.st_mtime_ns
    assert memory.read_json_mtime_cached(path) == {"person_preferences": {"owner": ["new"]}}

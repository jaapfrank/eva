"""AIDE² sees the loaded release. Only the trusted loader supplies overrides."""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Mapping

ACTIVE_SOURCES: Mapping[str, Path] = {}
PATCH_HELP = 'Lees de actuele bron met lees_eigen_broncode. Stuur zelf een uniek exact blok als {"zoek":"oude code","vervang":"nieuwe code"} en geef een gedragstest mee.'


def source_path(root: Path, overrides: Mapping[str, Path], rel: str) -> Path:
    if not rel.endswith(".py") or any(p in {"", ".", ".."} for p in rel.split("/")) or "\\" in rel:
        raise ValueError("Ongeldig bronpad.")
    base = root / rel
    if base.resolve() != base:
        raise ValueError("Geen bron via een koppeling.")
    return overrides.get(rel, base)


def source_index(root: Path, overrides: Mapping[str, Path]) -> list[str]:
    return sorted({p.relative_to(root).as_posix() for p in root.rglob("*.py")} | overrides.keys())


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    if len(dict(items)) != len(items):
        raise ValueError("Dubbele sleutel.")
    return dict(items)


def _retry(reason: str, query: str = "") -> dict[str, Any]:
    hint = {"actie": "lees_eigen_broncode", "doel_pad_of_id": "zoek:" + query} if query else {}
    return {"ok": False, "installed": False, "status": "needs_source_patch",
            "next_read": hint, "message_nl": reason + " " + PATCH_HELP}


def prepare_patch(engine: Any, target: str, raw: str, *, proposal: bool = False) -> tuple[dict[str, str], dict[str, Any]]:
    """One edit protocol for self-update and PR. Never interpret instructions as file contents."""
    data: dict[str, Any]
    if raw.lstrip().startswith(("{", "[")):
        try:
            data = json.loads(raw, object_pairs_hook=_unique)
        except ValueError:
            return {}, _retry("Ongeldige JSON of dubbele sleutel.")
        if not isinstance(data, dict) or not data:
            return {}, _retry("Geef één wijziging of een object met bestandspaden en volledige code.")
    elif target and raw.strip():
        data = {target: raw}
    else:
        return {}, _retry("Bestand of code ontbreekt.")

    edit = "zoek" in data or "vervang" in data
    if edit:
        if (set(data) - {"zoek", "vervang", "pad"} or not isinstance(data.get("zoek"), str)
                or not data["zoek"].strip() or not isinstance(data.get("vervang"), str)
                or not isinstance(data.get("pad", target), str) or data["zoek"] == data["vervang"]):
            return {}, _retry("Het zoekblok of de wijziging is ongeldig.")
        entries = {data.get("pad", target): data["vervang"]}
    else:
        if not all((proposal and k.startswith(("src/eva/", "development/tests/")) or k.endswith(".py"))
                   and isinstance(v, str) and v.strip() for k, v in data.items()):
            symbol = str(data.get("function", ""))
            return {}, _retry("Een beschrijving is nog geen bronwijziging.",
                              symbol if re.fullmatch(r"[\w.]{1,100}", symbol) else "")
        entries = data

    files: dict[str, str] = {}
    for key, content in entries.items():
        try:
            if proposal:
                from eva.operations.aide2_pr_proposal import normalize_repo_rel_path

                name = normalize_repo_rel_path(key)
                path = engine.repo_root / name
                if path.resolve() != path:
                    raise ValueError("Geen bron via een koppeling.")
                active = engine.active_sources.get(name.removeprefix("src/eva/"))
                if active and (not path.is_file() or active.read_bytes() != path.read_bytes()):
                    return {}, {"ok": False, "status": "proposal_base_mismatch",
                                "message_nl": "De PR-basis wijkt af van de actieve code. Vergelijk eerst met de actuele werkmap."}
            else:
                if key.startswith(("/", "\\")) or ":" in key:
                    raise ValueError("Gebruik een relatief bronpad.")
                name = engine._normalize_eva_rel_path(key)
                path = source_path(engine.eva_src_root, engine.active_sources, name)
                if engine.is_protected_source_path(name):
                    raise ValueError("Dit bestand is beschermd.")
            if name in files:
                return {}, _retry("Meer dan één wijziging voor hetzelfde bestand.")
            if edit:
                text = path.read_text(encoding="utf-8")
                if text.count(data["zoek"]) != 1:
                    return {}, _retry("Zoekblok ontbreekt of komt meermaals voor. Neem extra regels context op.")
                content = text.replace(data["zoek"], content, 1)
            files[name] = content
        except ValueError as exc:
            return {}, {"ok": False, "status": "protected_boundary_refused", "message_nl": str(exc)}
        except OSError:
            return {}, _retry("Doelbestand niet leesbaar.")
    return files, {}

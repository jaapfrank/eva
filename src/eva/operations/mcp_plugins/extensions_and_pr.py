"""MCP plugin for Eva's persistent extension layer (#325) and safe core-PR proposals (#326)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from eva.operations.aide2_pr_proposal import Aide2CorePrProposalEngine, normalize_repo_rel_path
from eva.operations.eva_extensions import EvaExtensionManager


class ExtensionsAndPrMixin:
    runtime_root: Path
    aide2: Any
    handle_capability_tool: Any

    def _handle_core_pr_proposal_action(
        self,
        *,
        actie: str,
        target: str,
        hypothesis: str,
        code_or_json: str,
        tests_raw: str,
        open_pr: bool,
    ) -> dict[str, Any]:
        eng = Aide2CorePrProposalEngine(runtime_root=self.runtime_root, repo_root=self.aide2.repo_root)
        if actie == "overzicht_kern_prs":
            return eng.list_proposals()
        cand_pr: dict[str, str] = {}
        if code_or_json.strip().startswith("{"):
            try:
                pm = json.loads(code_or_json.strip())
            except ValueError:
                pm = None
            if isinstance(pm, dict) and "zoek" in pm and "vervang" in pm:
                try:
                    norm_p = normalize_repo_rel_path(str(pm.get("pad") or target))
                except ValueError as exc:
                    return {"ok": False, "status": "protected_boundary_refused", "message_nl": str(exc)}
                repo_root = self.aide2.repo_root.resolve()
                sf = repo_root / norm_p
                if sf.is_symlink() or not sf.is_file() or not sf.resolve().is_relative_to(repo_root):
                    return {"ok": False, "status": "protected_boundary_refused", "message_nl": f"Bestand `{norm_p}` is niet veilig leesbaar binnen de repository."}
                existing_txt = sf.read_text(encoding="utf-8")
                if str(pm["zoek"]) not in existing_txt:
                    return {"ok": False, "message_nl": f"Zoekblok niet gevonden in `{norm_p}`."}
                cand_pr[norm_p] = existing_txt.replace(str(pm["zoek"]), str(pm["vervang"]), 1)
            elif isinstance(pm, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in pm.items()):
                cand_pr = pm
        if not cand_pr and target and code_or_json.strip():
            cand_pr = {target: code_or_json}
        return eng.propose_core_change(
            title=hypothesis or f"Kernwijziging {target}",
            summary_nl=hypothesis,
            candidate_files=cand_pr,
            pytest_target=tests_raw,
            open_pr=open_pr,
        )

    def handle_eva_extensions_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        mgr = EvaExtensionManager(
            self.runtime_root,
            capability_runner=lambda cid, params: self.handle_capability_tool(
                {"action": "run", "capability_id": cid, "params_json": json.dumps(params, ensure_ascii=False)}
            ),
        )
        actie = str(args.get("actie") or "overzicht").strip().lower()
        ext_id = str(args.get("extensie_id") or "").strip()
        if actie == "overzicht":
            return mgr.list_extensions()
        try:
            if actie == "test_en_activeer":
                cfg_raw = str(args.get("config_json") or "").strip()
                cfg = json.loads(cfg_raw) if cfg_raw.startswith("{") else {}
                if not isinstance(cfg, dict):
                    cfg = {}
                raw_trig = cfg.get("trigger")
                if isinstance(raw_trig, Mapping):
                    trig: Mapping[str, Any] = raw_trig
                else:
                    parsed_trig = json.loads(str(args.get("trigger_json") or "{}") or "{}")
                    trig = parsed_trig if isinstance(parsed_trig, Mapping) else {}
                raw_acts = cfg.get("acties")
                if not isinstance(raw_acts, list):
                    raw_acts = cfg.get("actions")
                acts: Any = raw_acts if isinstance(raw_acts, list) else json.loads(str(args.get("acties_json") or "[]") or "[]")
                return mgr.test_and_activate_extension(
                    extension_id=ext_id or str(args.get("titel") or ""),
                    title=str(args.get("titel") or cfg.get("titel") or ext_id),
                    description=str(cfg.get("beschrijving") or args.get("beschrijving") or ""),
                    trigger=trig,
                    actions=acts,
                    enabled=True,
                    sample_entity_id=str(cfg.get("voorbeeld_entity_id") or args.get("voorbeeld_entity_id") or ""),
                )
            if actie == "test_live_nu":
                return mgr.test_live_now(ext_id)
            if actie == "pauzeer":
                return mgr.set_enabled(ext_id, enabled=False)
            if actie == "hervat":
                return mgr.set_enabled(ext_id, enabled=True)
            if actie == "verwijder":
                return mgr.delete_extension(ext_id)
            if actie == "rollback":
                return mgr.rollback_extension(ext_id)
        except (ValueError, TypeError) as exc:
            return {"ok": False, "message_nl": str(exc)}
        return {"ok": False, "message_nl": f"Onbekende extensie-actie: {actie}"}


__all__ = ["ExtensionsAndPrMixin"]

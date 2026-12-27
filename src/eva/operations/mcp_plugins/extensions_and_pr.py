"""MCP plugin for Eva's persistent extension layer (#325) and safe core-PR proposals (#326)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from eva.operations.aide2_pr_proposal import Aide2CorePrProposalEngine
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
        autonomous: bool = False,
        request: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        eng = Aide2CorePrProposalEngine(runtime_root=self.runtime_root, repo_root=self.aide2.repo_root)
        if actie == "overzicht_kern_prs":
            return eng.list_proposals()
        from eva.operations.aide2_source import prepare_patch

        cand_pr, issue = prepare_patch(self.aide2, target, code_or_json, proposal=True)
        if issue:
            return issue
        if autonomous:
            from eva.operations.aide2_practice import eligible
            if not tests_raw or not hypothesis or not request or not eligible(self.aide2, dict(request)):
                return {"ok": False, "installed": False, "status": "skill_review_required",
                        "message_nl": "Eerst de pakketproef. Gebruik het vrijgegeven incident-ID, hypothese en gedragstest."}
            open_pr = False
        return eng.propose_core_change(
            title=f"Kernvoorstel {target}" if autonomous else hypothesis or f"Kernwijziging {target}",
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

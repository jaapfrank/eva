"""AIDE² self-repair, GitHub Issues, LAN overview, upstream MCP registry & `discover_tools` (< 180 LOC)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Mapping

from eva.adapters.connectors.mcp_registration import canonical_mcp_endpoint
from eva.application.home_proprioception import HomeProprioceptionManager
from eva.operations.mcp_plugins.catalog import BUILTIN_TOOL_DEFINITIONS, TOOL_GUIDES_NL
from eva.operations.mcp_plugins.common import (
    detect_local_unifi_console,
    read_private_json,
    slugify_id,
    utc_now_iso,
    write_private_json,
)


class OpsSandboxMixin:
    runtime_root: Path
    mp_dir: Path
    capabilities_dir: Path
    gateways_file: Path
    vault: Any
    aide2: Any
    github_issues: Any
    _lock: threading.Lock
    _get_credentials: Any
    _http_request: Any
    _call_loopback_module_action: Any
    _run_isolated_capability: Any
    _sync_unified_skills_index: Any
    handle_capability_tool: Any
    handle_spatial_card_tool: Any
    list_services: Any
    list_capabilities: Any
    list_knowledge_bank_items: Any

    def discover_tools_catalog(self, query: str = "") -> dict[str, Any]:
        q = (query or "").strip().lower()
        matched = [
            {
                "name": t["name"],
                "operation_kind": t["operation_kind"],
                "description": t["description"],
                "required_params": t["input_schema"]["required"],
                "guide_nl": TOOL_GUIDES_NL.get(t["name"], t["completion_guidance"]),
            }
            for t in BUILTIN_TOOL_DEFINITIONS
            if not q or q in t["name"].lower() or q in t["description"].lower() or q in TOOL_GUIDES_NL.get(t["name"], "").lower()
        ]
        return {"ok": True, "query": query, "count": len(matched), "tools": matched}

    def handle_aide2_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        actie = str(args.get("actie") or "status_en_diagnose").strip().lower()
        target, hypothesis = str(args.get("doel_pad_of_id") or "").strip(), str(args.get("hypothese_of_doel") or "").strip()
        code_or_json, tests_raw = str(args.get("nieuwe_code_of_json") or ""), str(args.get("test_cases_of_pytest") or "").strip()
        apply_live = bool(args.get("pas_direct_toe", True))

        if actie == "status_en_diagnose":
            diag = self.aide2.diagnose_and_self_heal(auto_repair=True if self.runtime_root == Path("/var/lib/eva2-local") else apply_live)
            hw, svcs, lease = diag["checks"].get("hardware") or {}, diag["checks"].get("services_and_ports") or {}, diag["checks"].get("model_lease") or {}
            metrics = [
                {"label": "CPU & Geheugen", "waarde": f"{hw.get('cpu_cores', '?')} cores · {hw.get('ram_available_gib', '?')}/{hw.get('ram_total_gib', '?')} GiB", "hint": f"Load {hw.get('load_1m', 0)}"},
                {"label": "Services & Lease", "waarde": f"{sum(1 for v in svcs.values() if v)}/{len(svcs)} actief", "hint": f"AI-lease: {lease.get('hours_remaining', '?')}u"},
            ]
            self.handle_spatial_card_tool({"kaart_type": "metrics_overzicht", "titel": "🧬 AIDE² Systeem- & Zelfherstelstatus", "ondertitel": "Live diagnose door Eva", "accent": "emerald" if not diag.get("open_incidents") else "amber", "metrics_json": json.dumps(metrics, ensure_ascii=False), "items_json": "[]", "acties_json": "[]"})
            return diag
        if actie == "lees_eigen_broncode":
            s_ln, e_ln = (int(code_or_json.split(":")[0]), int(code_or_json.split(":")[1])) if re.fullmatch(r"\d+\s*:\s*\d+", code_or_json.strip()) else (1, 200)
            if target.endswith(".py") or "/" in target or target.lower().startswith(("zoek:", "search:", "grep:")):
                return self.aide2.read_own_source(target, start_line=s_ln, end_line=e_ln)
            cap = self.handle_capability_tool({"action": "inspect", "capability_id": target})
            return cap if cap.get("ok") else self.aide2.read_own_source(target or "operations/appliance_fastpath.py", start_line=s_ln, end_line=e_ln)
        if actie == "evolueer_vaardigheid":
            cid = slugify_id(target, fallback="aide2_skill")
            if not code_or_json.strip():
                return {"ok": False, "message_nl": "Geef kandidaat Python-code (of max 3 kandidaten als JSON-lijst) op in `nieuwe_code_of_json`."}
            candidates: list[tuple[str, str]] = []
            if code_or_json.lstrip().startswith("["):
                try:
                    arr = json.loads(code_or_json)
                    if isinstance(arr, list):
                        for idx_c, item_c in enumerate(arr[:3]):
                            if isinstance(item_c, dict) and item_c.get("python_code"):
                                candidates.append((str(item_c.get("hypothesis") or hypothesis or f"variant_{idx_c + 1}"), str(item_c["python_code"])))
                            elif isinstance(item_c, str) and item_c.strip():
                                candidates.append((hypothesis or f"variant_{idx_c + 1}", item_c))
                except ValueError:
                    pass
            if not candidates:
                candidates = [(hypothesis or cid, code_or_json)]
            try:
                rc_in = json.loads(tests_raw) if tests_raw else [{}]
                cases = rc_in if isinstance(rc_in, list) and rc_in else ([rc_in] if isinstance(rc_in, dict) else [{}])
            except ValueError:
                cases = [{}]
            prev = read_private_json(self.capabilities_dir / f"{cid}.json", {})
            sid = str(prev.get("service_id") or "")

            def _eval_code(src: str) -> tuple[bool, float, int, list[Any], list[str]]:
                t0 = time.monotonic()
                ok_n, outs_l, errs_l = 0, [], []
                for tc in cases[:6]:
                    try:
                        tc_d = dict(tc) if isinstance(tc, dict) else {}
                        exp_k = tc_d.pop("_expect_keys", None)
                        ov = self._run_isolated_capability(capability_id=cid, service_id=sid, source_code=src, params=tc_d)
                        if isinstance(exp_k, list) and not all(k in ov for k in exp_k):
                            raise ValueError(f"Verwachte sleutels ontbreken: {exp_k}")
                        outs_l.append(ov)
                        ok_n += 1
                    except Exception as exc:
                        errs_l.append(str(exc))
                el_ms = max(1.0, (time.monotonic() - t0) * 1000.0)
                all_p = ok_n == len(cases[:6]) and not errs_l
                s_bon = round(min(0.049, 5.0 / max(50.0, el_ms)), 4) if all_p else 0.0
                sc = round(min(1.0, (ok_n / max(1, len(cases[:6]))) * 0.95 + s_bon), 4)
                return all_p, sc, ok_n, outs_l, errs_l

            prev_score = _eval_code(str(prev["python_code"]))[1] if (prev.get("verified") and prev.get("python_code")) else -1.0
            best_cand: dict[str, Any] | None = None
            attempts_out: list[dict[str, Any]] = []
            for idx_a, (cand_hyp, cand_code) in enumerate(candidates[:3]):
                all_ok, score, passed, outs, errs = _eval_code(cand_code)
                code_sha = hashlib.sha256(cand_code.encode("utf-8")).hexdigest()
                stage_lbl = "draft" if idx_a == 0 and not prev else ("debug" if errs else "improve")
                tree = self.aide2.record_aide2_node(tree_id=f"cap_{cid}", goal=cand_hyp or cid, target_kind="capability", stage=stage_lbl, hypothesis=cand_hyp or cid, passed=all_ok, score=score, candidate_sha256=code_sha, error_trace="; ".join(errs)[:240])
                rec_attempt = {"attempt": idx_a + 1, "ok": all_ok, "score": score, "passed_cases": passed, "total_cases": len(cases[:6]), "sample_outputs": outs[:3], "errors": errs, "code": cand_code, "code_sha": code_sha, "hypothesis": cand_hyp, "aide2_tree": tree}
                attempts_out.append({k: v for k, v in rec_attempt.items() if k != "code"})
                if best_cand is None or (all_ok and (not best_cand["ok"] or score > best_cand["score"])):
                    best_cand = rec_attempt
            assert best_cand is not None
            promoted = bool(best_cand["ok"] and apply_live and best_cand["score"] > prev_score)
            if promoted:
                now_iso = utc_now_iso()
                write_private_json(self.capabilities_dir / f"{cid}.json", {"contract": "EvaCustomCapability/v1", "capability_id": cid, "title": str(prev.get("title") or cid)[:100], "description": (best_cand["hypothesis"] or str(prev.get("description") or ""))[:500], "service_id": sid, "python_code": best_cand["code"], "code_sha256": best_cand["code_sha"], "aide2_score": best_cand["score"], "verified": True, "last_run_at": now_iso, "updated_at": now_iso})
                self._sync_unified_skills_index()
                self.aide2.mark_incident_resolved(f"capability:{cid}", f"AIDE² promotie (score={best_cand['score']})")
            return {"ok": bool(best_cand["ok"]), "capability_id": cid, "score": best_cand["score"], "previous_score": prev_score if prev_score >= 0 else None, "passed_cases": best_cand["passed_cases"], "total_cases": best_cand["total_cases"], "installed": promoted, "promoted": promoted, "attempts": attempts_out, "sample_outputs": best_cand["sample_outputs"], "errors": best_cand["errors"], "aide2_tree": best_cand["aide2_tree"]}
        if actie == "zelf_update_broncode":
            cand_files: dict[str, str] = {}
            if code_or_json.strip().startswith("{"):
                try:
                    pm = json.loads(code_or_json.strip())
                    if isinstance(pm, dict) and "zoek" in pm and "vervang" in pm:
                        np = self.aide2._normalize_eva_rel_path(str(pm.get("pad") or target).strip())
                        sf = self.aide2.eva_src_root / np
                        if not sf.is_file() or str(pm["zoek"]) not in sf.read_text(encoding="utf-8"):
                            return {"ok": False, "message_nl": f"Zoekblok niet gevonden in `{np}`."}
                        cand_files[np] = sf.read_text(encoding="utf-8").replace(str(pm["zoek"]), str(pm["vervang"]), 1)
                    elif isinstance(pm, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in pm.items()):
                        cand_files = pm
                except ValueError:
                    pass
            if not cand_files:
                if not target or not code_or_json.strip():
                    return {"ok": False, "message_nl": "Geef `doel_pad_of_id` en patch/broncode op."}
                cand_files = {target: code_or_json}
            pt = tests_raw if (tests_raw.startswith("development/tests/") or tests_raw.endswith(".py")) else ""
            return self.aide2.evaluate_and_apply_self_update(tree_id=f"src_{slugify_id(target or 'patch', fallback='patch')}", goal=hypothesis or f"Update {target}", hypothesis=hypothesis or "Zelf-update", mode="self_repair" if "fix" in hypothesis.lower() or "herstel" in hypothesis.lower() else "module_creation", candidate_files=cand_files, validation_python="" if pt else tests_raw, pytest_target=pt, apply_live=apply_live, post_install_callback=(lambda: self._call_loopback_module_action("reload_after_self_update", {})) if apply_live else None)
        if actie == "stel_kern_pr_voor":
            from eva.operations.aide2_pr_proposal import Aide2CorePrProposalEngine

            cand_pr: dict[str, str] = {}
            if code_or_json.strip().startswith("{"):
                try:
                    pm = json.loads(code_or_json.strip())
                    if isinstance(pm, dict) and "zoek" in pm and "vervang" in pm:
                        raw_p = str(pm.get("pad") or target).strip().replace("\\", "/").lstrip("/")
                        sf = self.aide2.repo_root / raw_p
                        if not sf.is_file() or str(pm["zoek"]) not in sf.read_text(encoding="utf-8"):
                            return {"ok": False, "message_nl": f"Zoekblok niet gevonden in `{raw_p}`."}
                        cand_pr[raw_p] = sf.read_text(encoding="utf-8").replace(str(pm["zoek"]), str(pm["vervang"]), 1)
                    elif isinstance(pm, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in pm.items()):
                        cand_pr = pm
                except ValueError:
                    pass
            if not cand_pr and target and code_or_json.strip():
                cand_pr = {target: code_or_json}
            eng = Aide2CorePrProposalEngine(runtime_root=self.runtime_root, repo_root=self.aide2.repo_root)
            return eng.propose_core_change(title=hypothesis or f"Kernwijziging {target}", summary_nl=hypothesis, candidate_files=cand_pr, pytest_target=tests_raw, open_pr=apply_live)
        if actie == "overzicht_kern_prs":
            from eva.operations.aide2_pr_proposal import Aide2CorePrProposalEngine

            return Aide2CorePrProposalEngine(runtime_root=self.runtime_root, repo_root=self.aide2.repo_root).list_proposals()
        if actie == "rollback_laatste_update":
            rb = self.aide2.rollback_self_update(target)
            if rb.get("ok"):
                self._call_loopback_module_action("reload_after_self_update", {})
            return rb
        if actie == "sluit_incident":
            closed = self.aide2.mark_incident_resolved(target or "engineering:", hypothesis or "Afgesloten")
            return {"ok": True, "closed": closed, "open_incidents": self.aide2.summary()["open_incidents"]}
        return {"ok": False, "message_nl": f"Onbekende AIDE² actie: {actie}"}

    def handle_eva_extensions_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        from eva.operations.eva_extensions import EvaExtensionManager

        mgr = EvaExtensionManager(
            self.runtime_root,
            capability_runner=lambda cid, params: self.handle_capability_tool({"action": "run", "capability_id": cid, "params_json": json.dumps(params, ensure_ascii=False)}),
        )
        actie = str(args.get("actie") or "overzicht").strip().lower()
        ext_id = str(args.get("extensie_id") or "").strip()
        if actie == "overzicht":
            return mgr.list_extensions()
        try:
            if actie == "test_en_activeer":
                trig = json.loads(str(args.get("trigger_json") or "{}") or "{}")
                acts = json.loads(str(args.get("acties_json") or "[]") or "[]")
                return mgr.test_and_activate_extension(
                    extension_id=ext_id or str(args.get("titel") or ""),
                    title=str(args.get("titel") or ext_id),
                    description=str(args.get("beschrijving") or ""),
                    trigger=trig,
                    actions=acts,
                    enabled=True,
                    sample_entity_id=str(args.get("voorbeeld_entity_id") or ""),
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

    def handle_github_issues_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        actie, repo = str(args.get("actie") or "status").strip(), str(args.get("repo") or "").strip()
        if actie == "status": return self.github_issues.status(repo=repo)
        if actie == "start_inloglink": return self.github_issues.start_device_login(repo=repo)
        if actie == "voltooi_inlog": return self.github_issues.complete_device_login(repo=repo)
        if actie == "overzicht": return self.github_issues.list_open_issues(repo=repo)
        if actie == "meld_issue":
            rn = args.get("issue_nummer")
            return self.github_issues.report_or_update_issue(title=str(args.get("titel") or ""), body=str(args.get("beschrijving") or ""), kind=str(args.get("soort") or "bug"), priority=str(args.get("prioriteit") or "P1-hoog"), issue_number=int(rn) if isinstance(rn, int) and rn > 0 else None, repo=repo)
        return {"ok": False, "message_nl": f"Onbekende GitHub-actie: {actie}"}

    def discover_overview(self, *, scan_lan: bool = False) -> dict[str, Any]:
        lan_devs: list[dict[str, Any]] = []
        if os.name != "nt":
            try:
                hp = HomeProprioceptionManager(self.mp_dir)
                if scan_lan: hp.run_lan_scan(max_subnets=1)
                lan_devs = [{"device_id": d.get("device_id"), "kind": d.get("kind"), "display_name": d.get("display_name"), "ip": d.get("ip"), "port": d.get("port")} for d in (hp.status().get("devices") or [])[:24] if isinstance(d, dict)]
            except Exception:
                pass
        ha_flows: list[dict[str, Any]] = []
        try:
            from eva.operations.ha_headless_pairing import HeadlessHaPairingService

            ha_flows = list(HeadlessHaPairingService(self.runtime_root, hub=self).discover_flows().get("flows") or [])[:16]
        except Exception:
            pass
        mods = self._call_loopback_module_action("status", {})
        return {"ok": True, "appliance_modules": mods.get("modules", []) if isinstance(mods, dict) else [], "ha_hey_eva_status": mods.get("ha_voice", {}) if isinstance(mods, dict) else {}, "configured_vault_services": self.list_services(), "custom_capabilities": self.list_capabilities(), "knowledge_bank_items": [{"item_id": r["item_id"], "title": r["title"], "category": r["category"]} for r in self.list_knowledge_bank_items()[:24]], "discovered_lan_devices": lan_devs, "ha_discovered_devices": ha_flows, "home_assistant_detected": {"token_configured": (self.runtime_root / "secrets" / "home-assistant-token").is_file()}, "unifi_console_detected": detect_local_unifi_console()}

    def list_registered_gateways(self) -> list[dict[str, Any]]:
        rows = read_private_json(self.gateways_file, {"gateways": []}).get("gateways")
        return [dict(r) for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def register_gateway(self, body: dict[str, Any]) -> dict[str, Any]:
        name, endpoint = str(body.get("name") or "").strip(), canonical_mcp_endpoint(str(body.get("url") or ""))
        with self._lock:
            rows = self.list_registered_gateways()
            ex = next((r for r in rows if r.get("name") == name), None)
            if ex: return ex
            gw_id = "gw_" + hashlib.sha256(f"{name}:{endpoint}".encode("utf-8")).hexdigest()[:24]
            row: dict[str, Any] = {"id": gw_id, "name": name, "url": endpoint, "transport": str(body.get("transport") or "STREAMABLEHTTP"), "visibility": str(body.get("visibility") or "private")}
            if body.get("auth_type") == "bearer" and isinstance(body.get("auth_token"), str):
                self.vault.store_secret(device_id=slugify_id(gw_id, fallback="mcp_gw"), secret_value=body["auth_token"], credential_kind="bearer_token")
                row["has_upstream_bearer"] = True
            rows.append(row)
            write_private_json(self.gateways_file, {"gateways": rows[:64]})
            return row

    def discover_upstream_tools(self, gateway_id: str) -> list[dict[str, Any]]:
        gw = next((r for r in self.list_registered_gateways() if r.get("id") == gateway_id), None)
        if gw is None: return []
        hdrs = {"Content-Type": "application/json", "Accept": "application/json"}
        if gw.get("has_upstream_bearer"):
            _, tok = self._get_credentials(slugify_id(gateway_id, fallback="mcp_gw"))
            hdrs["Authorization"] = f"Bearer {tok}"
        st, _, raw = self._http_request(gw["url"], "POST", gw["url"], headers=hdrs, body_bytes=b'{"jsonrpc":"2.0","id":"list-1","method":"tools/list","params":{}}', verify_tls=False)
        tools = ((json.loads(raw.decode("utf-8", errors="replace")).get("result") or {}).get("tools") or []) if st == 200 and raw else []
        return [{"id": f"{gateway_id}:{t['name']}", "gatewayId": gateway_id, "name": t["name"], "description": str(t.get("description") or ""), "inputSchema": t.get("inputSchema") or {"type": "object", "properties": {}}, "integrationType": "MCP", "requestType": "SSE", "enabled": True, "deprecated": False, "reachable": True, "visibility": "private", "annotations": t.get("annotations") or {}} for t in tools[:64] if isinstance(t, dict) and isinstance(t.get("name"), str)]

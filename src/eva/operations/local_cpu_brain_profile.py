"""Hybrid 90%-local CPU nervous system & Local Basic (`4B-8B` Ollama/llama.cpp) brain profile (#196).

Keeps Eva responsive and €0-capable on affordable consumer mini-PCs without a dedicated GPU:
- Senses, speech, wake-word, speaker/face ONNX recognition, and household reflexes run 100% on CPU.
- When `Eva Core` routes to a local CPU model (`Ollama` / `llama.cpp` on `LOCAL_MODEL_HOSTS`),
  it automatically activates the compact `local_basic_cpu` toolset and concise instruction profile
  so `4B-8B` quantized CPU models execute conversations, timers, calendar, and smart-home actions
  reliably without cloud latency or 4,500-token schema bloat.
"""

from __future__ import annotations

import http.client
import json
from pathlib import Path
import re
from typing import Any, Mapping
from urllib.parse import urlsplit

from eva.operations.embodiment_bus import EmbodimentBus
from eva.operations.model_provider_settings import LOCAL_MODEL_HOSTS, ModelProviderSettings

LOCAL_BASIC_CORE_ACTIONS: frozenset[str] = frozenset({
    "control_or_read_smart_home",
    "send_camera_photo",
    "discover_tools",
    "use_vault_service",
    "beheer_gezinsbord",
    "beheer_wandscherm",
    "beheer_dagelijkse_automatiseringen",
    "beheer_gezins_kennisbank",
    "list_telegram_contacts",
    "send_telegram_message",
    "adopt_personal_interest",
    "memory_search",
    "search_personal_memory",
})

_KNOWN_APPLIANCE_ACTIONS: frozenset[str] = LOCAL_BASIC_CORE_ACTIONS | frozenset({
    "connect_service",
    "manage_connected_services",
    "discover_connector_tools",
    "use_connector_tool",
    "discover_network_and_vault",
    "request_owner_connection",
    "build_and_run_capability",
    "toon_interactieve_kaart",
    "lees_webpagina_diep",
    "bestuur_echte_browser",
    "maak_en_publiceer_creatie",
    "beheer_autonome_missies",
    "aide2_zelfontwikkeling_en_herstel",
    "voer_systeem_en_engineering_uit",
    "beheer_github_issues",
    "beheer_werkgeheugen_en_skills",
    "home_assistant_request",
    "read_home_assistant_inventory",
    "set_home_assistant_light",
    "set_home_assistant_switch",
    "read_home_assistant_history",
    "read_home_assistant_state",
    "create_home_assistant_state_automation",
    "create_home_assistant_advanced_state_automation",
    "create_bounded_durable_goal",
    "cancel_active_durable_goal",
    "research_current_options",
    "improve_isolated_repository",
    "edit_text_file_with_focused_validation",
})

LOCAL_BASIC_MAX_OUTPUT_TOKENS = 1024

LOCAL_BASIC_CPU_GUIDANCE_NL = (
    "[Lokale Basismodus op CPU actief: antwoord warm, beknopt en direct; "
    "gebruik alleen een tool wanneer een concrete huis-, agenda-, gezinsbord- of geheugenactie nodig is.]"
)

_SMALL_MODEL_RE = re.compile(r"(?:^|[:/_-])(?:[1-9]|1[0-4])b(?:$|[:/_.-])", re.IGNORECASE)
_LARGE_MODEL_RE = re.compile(r"(?:^|[:/_-])(?:2[7-9]|[3-9][0-9]|[1-9][0-9]{2})b(?:$|[:/_.-])", re.IGNORECASE)
_SECURITY_CONTEXT_MARKERS = (
    "gesprekspartner",
    "gezinshoofd",
    "familie_extern",
    "gast",
    "bekende",
    "actief profiel",
    "huisstatus",
    "huisbewustzijn",
    "huisregels",
    "privégegevens",
    "privegegevens",
    "karakter",
)


def is_local_cpu_endpoint(endpoint: str) -> bool:
    parsed = urlsplit(str(endpoint or "").strip())
    return bool(parsed.hostname and parsed.hostname.lower() in LOCAL_MODEL_HOSTS)


def is_local_basic_cpu_connection(row: Mapping[str, Any]) -> bool:
    endpoint = str(row.get("endpoint") or "").strip()
    if not is_local_cpu_endpoint(endpoint):
        return False
    model = str(row.get("model") or "").strip().lower()
    if _LARGE_MODEL_RE.search(model):
        return False
    if not model or model in {"local-model", "default"} or "gguf" in model or "q4_" in model or "q5_" in model:
        return True
    if _SMALL_MODEL_RE.search(model):
        return True
    # Any keyless local endpoint defaults to the CPU-friendly compact toolset unless explicitly >=27B
    return True


def _extract_discovered_tool_names(receipt: Any) -> tuple[set[str], bool]:
    """Return `(unlocked_tool_names, unlock_all_fallback)` from a `discover_tools` receipt."""
    found: set[str] = set()
    for attr in ("model_output", "output"):
        payload = getattr(receipt, attr, None)
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                payload = None
        if not isinstance(payload, Mapping):
            continue
        for list_key in ("tools", "matches", "results", "items"):
            items = payload.get(list_key)
            if not isinstance(items, (list, tuple)):
                continue
            for item in items:
                if isinstance(item, Mapping):
                    nm = str(item.get("name") or item.get("tool_name") or "").strip()
                    if nm:
                        found.add(nm)
                elif isinstance(item, str) and item.strip():
                    found.add(item.strip())
    return found, not bool(found)


def apply_local_basic_cpu_turn_profile(kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """Compact `available_actions` and `self_context` for `4B-8B` CPU local models."""
    out = dict(kwargs)
    avail = out.get("available_actions")
    if isinstance(avail, (tuple, list)) and avail:
        avail_set = {str(a) for a in avail}
        # Only prune when running with real appliance action catalogs; preserve synthetic 1-tool unit tests untouched.
        if avail_set & _KNOWN_APPLIANCE_ACTIONS:
            preserved: set[str] = set()
            unlock_all = False
            receipts = [*tuple(out.get("prior_actions") or ()), out.get("completed_action")]
            for rec in receipts:
                call = getattr(rec, "call", None) if rec is not None else None
                cname = str(getattr(call, "name", "") or "")
                if not cname:
                    continue
                preserved.add(cname)
                if cname in {"discover_tools", "discover_connector_tools"}:
                    if cname == "discover_connector_tools":
                        preserved.add("use_connector_tool")
                    disc_names, fallback_all = _extract_discovered_tool_names(rec)
                    preserved.update(disc_names)
                    if fallback_all:
                        unlock_all = True
            if not unlock_all:
                kept = tuple(a for a in avail if str(a) in LOCAL_BASIC_CORE_ACTIONS or str(a) in preserved)
                if kept:
                    out["available_actions"] = kept

    existing_sc = [str(note) for note in (out.get("self_context") or ()) if str(note).strip()]
    kept_sc: list[str] = []
    n_sc = len(existing_sc)
    for idx, note in enumerate(existing_sc):
        low_note = note.lower()
        is_security_or_tail = idx >= max(0, n_sc - 3) or any(m in low_note for m in _SECURITY_CONTEXT_MARKERS)
        if is_security_or_tail:
            kept_sc.append(note[:2400])
        elif idx < 2:
            kept_sc.append(note[:600])
    if LOCAL_BASIC_CPU_GUIDANCE_NL not in kept_sc:
        kept_sc.append(LOCAL_BASIC_CPU_GUIDANCE_NL)
    out["self_context"] = tuple(kept_sc)
    return out


def probe_local_cpu_llm_runtimes(*, timeout: float = 0.45) -> list[dict[str, Any]]:
    """Probe loopback-only Ollama (`11434`), `llama.cpp` (`8081`), and LM Studio (`1234`) without external traffic."""
    probes = (
        ("ollama", "127.0.0.1", 11434, "/api/tags", "http://127.0.0.1:11434/v1"),
        ("llamacpp", "127.0.0.1", 8081, "/v1/models", "http://127.0.0.1:8081/v1"),
        ("lmstudio", "127.0.0.1", 1234, "/v1/models", "http://127.0.0.1:1234/v1"),
    )
    found: list[dict[str, Any]] = []
    for engine, host, port, path, openai_ep in probes:
        conn = http.client.HTTPConnection(host, port=port, timeout=timeout)
        try:
            conn.request("GET", path, headers={"Accept": "application/json", "Connection": "close"})
            resp = conn.getresponse()
            if resp.status != 200:
                continue
            doc = json.loads(resp.read(131_072).decode("utf-8", errors="replace") or "{}")
            models: list[str] = []
            if isinstance(doc, Mapping):
                for m in (doc.get("models") or doc.get("data") or [])[:12]:
                    if isinstance(m, Mapping):
                        nm = str(m.get("name") or m.get("id") or "").strip()
                        if nm:
                            models.append(nm[:120])
            found.append({
                "engine": engine,
                "endpoint": openai_ep,
                "reachable": True,
                "models": models,
            })
        except Exception:
            continue
        finally:
            conn.close()
    return found


def build_hybrid_nervous_system_status(
    runtime_root: Path,
    *,
    probe_local_llm: bool = False,
) -> dict[str, Any]:
    """Summarize Eva's 90%-local €0 CPU senses/reflexes, pluggable brain mode, and embodiment bus."""
    rt = Path(runtime_root)
    mp_dir = rt / "work" / "model-providers"
    sherpa_spk = (rt / "wakeword" / "sherpa" / "speaker" / "speaker_embedding.onnx").is_file()
    face_det = (rt / "models" / "buffalo_l" / "det_10g.onnx").is_file()
    face_rec = (rt / "models" / "buffalo_l" / "w600k_r50.onnx").is_file()

    brain_mode = "smart_hybrid"
    active_provider = "codex_oauth"
    active_model = "default"
    try:
        st = ModelProviderSettings(mp_dir).read()
        sel = st.get("selected_id")
        conns = st.get("connections") or {}
        if isinstance(sel, str) and isinstance(conns.get(sel), Mapping):
            row = conns[sel]
            active_provider = str(row.get("kind") or "openai_compatible")
            active_model = str(row.get("model") or "")
            if is_local_basic_cpu_connection(row):
                brain_mode = "local_basic_cpu"
    except Exception:
        pass

    return {
        "contract": "EvaHybridNervousSystemStatus/v1",
        "local_cpu_senses_and_reflexes": {
            "gpu_required": False,
            "idle_cloud_token_burn": 0,
            "hearing_sherpa_speaker_512d_ready": sherpa_spk,
            "vision_scrfd_arcface_onnx_ready": face_det and face_rec,
            "voice_single_lufs_normalized_pipeline": True,
            "zero_token_fastpath_and_proactive_scheduler": True,
        },
        "brain_socket": {
            "mode": brain_mode,
            "active_provider": active_provider,
            "active_model": active_model,
            "supported_sockets": ["openai_codex", "anthropic", "gemini", "openai_compatible_cloud", "ollama_llamacpp_local_cpu"],
            "local_cpu_runtimes": probe_local_cpu_llm_runtimes() if probe_local_llm else [],
        },
        "embodiment": EmbodimentBus(rt).status(),
    }

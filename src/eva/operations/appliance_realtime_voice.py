"""Full-duplex Realtime Voice Engine for Eva's 3D Stage (`gpt-realtime-2.1`, `gpt-realtime-2.1-mini`, `gemini-3.8-live`, and Codex WebRTC).

Supports:
1. OpenAI Realtime WebRTC (`gpt-realtime-2.1`, `gpt-realtime-2.1-mini`) via vaulted OpenAI API key
   OR zero-extra-key ChatGPT/Codex OAuth WebRTC (`codex app-server` `thread/realtime/start`).
2. Google Gemini 3.8 Live (`gemini-3.8-live`) full-duplex native audio WebSocket (`BidiGenerateContent`)
   with server-side vaulted API key, automatic model alias fallback, barge-in, and live Eva Core tool calls.
3. Warm Dutch neural TTS (`nl-NL-FennaNeural` via `edge_tts`) with bounded LRU cache so typed turns and
   wizard greetings never fall back to robotic OS SAPI5 speech.
"""

from __future__ import annotations

import atexit
import asyncio
from collections import OrderedDict
from concurrent.futures import Future
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
import http.client
import http.server
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import quote
from uuid import uuid4
import xml.etree.ElementTree as ET

from eva.application.guest_conversation import GUEST_INSTRUCTIONS, guest_session
from eva.data_paths import model_provider_dir


CODEX_V3_SUPPORTED_VOICES: frozenset[str] = frozenset(
    {"juniper", "maple", "spruce", "ember", "vale", "breeze", "arbor", "sol", "cove"}
)
_CODEX_V3_VOICE_ALIASES: dict[str, str] = {
    "marin": "juniper",
    "coral": "breeze",
    "cedar": "cove",
    "sage": "spruce",
    "alloy": "vale",
    "shimmer": "maple",
}


def normalize_codex_v3_voice(voice: str | None) -> str:
    """Map UI voice choices to a voice accepted by Codex `version='v3'` WebRTC."""
    raw = (voice or "").strip().lower()
    if raw in CODEX_V3_SUPPORTED_VOICES:
        return raw
    return _CODEX_V3_VOICE_ALIASES.get(raw, "juniper")


REALTIME_MODEL_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "model_id": "gpt-realtime-2.1",
        "label": "OpenAI GPT Realtime 2.1 (Aanbevolen · Één uniforme stem)",
        "provider": "openai_realtime",
        "transport": "webrtc",
        "default_voice": "juniper",
        "voices": ["juniper", "sol", "vale", "breeze", "cove", "spruce", "ember", "maple", "arbor"],
        "summary_nl": "Eén natuurlijke stem voor zowel doorlopend live gesprek als getypte antwoorden, via je eigen ChatGPT-koppeling (geen extra API-sleutel nodig).",
    },
    {
        "model_id": "gpt-realtime-2.1-mini",
        "label": "OpenAI GPT Realtime 2.1 Mini (Razendsnel & licht)",
        "provider": "openai_realtime",
        "transport": "webrtc",
        "default_voice": "juniper",
        "voices": ["juniper", "sol", "vale", "breeze", "cove", "spruce", "ember", "maple", "arbor"],
        "summary_nl": "Ultralage latentie met dezelfde uniforme stem voor live spraak én getypte antwoorden.",
    },
    {
        "model_id": "gemini-3.8-live",
        "label": "Google Gemini 3.8 Live (Native Audio)",
        "provider": "gemini_live",
        "transport": "gemini_ws",
        "default_voice": "Aoede",
        "voices": ["Aoede", "Kore", "Leda", "Puck", "Charon"],
        "summary_nl": "Google's native full-duplex spraakmodel met expressieve Nederlandse stem en live onderbreking.",
    },
)

VALID_REALTIME_MODELS = {m["model_id"]: m for m in REALTIME_MODEL_CATALOG}

_NEURAL_TTS_CACHE_LOCK = threading.Lock()
_NEURAL_TTS_CACHE: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
_NEURAL_TTS_IN_FLIGHT: dict[tuple[str, str], Future[tuple[bytes, str] | None]] = {}
_NEURAL_TTS_JOIN_TIMEOUT_S = 1.0
_MAX_TTS_CACHE_ITEMS = 72

_PERSON_CARD_VOICE_CACHE_LOCK = threading.Lock()
_PERSON_CARD_VOICE_CACHE: dict[str, tuple[float, int, Any]] = {}


def _read_voice_json_mtime_cached(path: Path) -> Any:
    try:
        st = path.stat()
    except OSError:
        return None
    key = str(path)
    with _PERSON_CARD_VOICE_CACHE_LOCK:
        hit = _PERSON_CARD_VOICE_CACHE.get(key)
        if hit is not None and hit[0] == st.st_mtime and hit[1] == st.st_size:
            return hit[2]
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    with _PERSON_CARD_VOICE_CACHE_LOCK:
        if len(_PERSON_CARD_VOICE_CACHE) > 24:
            _PERSON_CARD_VOICE_CACHE.clear()
        _PERSON_CARD_VOICE_CACHE[key] = (st.st_mtime, st.st_size, parsed)
    return parsed


_HINDSIGHT_META_SUFFIX_RE = re.compile(
    r"\s*\|\s*(?:Involving|Where|When|Who|What|Why|Context|Source)\b.*$",
    re.IGNORECASE,
)


def _clean_dutch_voice_fact(raw: str, *, max_chars: int = 160) -> str:
    """Strip English Hindsight metadata suffixes (`| Involving:`, `| Where:`, `| When:`) and clip cleanly."""
    cleaned = _HINDSIGHT_META_SUFFIX_RE.sub("", str(raw or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        return ""
    if len(cleaned) <= max_chars:
        return cleaned
    clipped = cleaned[:max_chars]
    last_space = clipped.rfind(" ")
    return (clipped[:last_space] if last_space >= max_chars // 2 else clipped).rstrip(" ,;:-|")


def _clean_voice_memory_lines(values: Iterable[object]) -> list[str]:
    return [
        cleaned for value in values
        if isinstance(value, str) and (cleaned := _clean_dutch_voice_fact(value, max_chars=160))
    ]


def _load_owner_person_card_voice_lines() -> list[str]:
    """Load the compact 0600 owner person & project card + open connection goals in <0.2ms for Live Voice."""
    mp_dir = model_provider_dir()
    out: list[str] = []
    pc_raw = _read_voice_json_mtime_cached(mp_dir / "owner-person-card.json")
    if isinstance(pc_raw, dict):
        facts_raw = pc_raw.get("facts")
        if isinstance(facts_raw, list):
            seen_facts: set[str] = set()
            facts: list[str] = []
            for f in facts_raw:
                if not isinstance(f, str):
                    continue
                clean_f = _clean_dutch_voice_fact(f, max_chars=160)
                key = clean_f.lower()
                if clean_f and key not in seen_facts:
                    seen_facts.add(key)
                    facts.append(clean_f)
                    if len(facts) >= 8:
                        break
            if facts:
                out.append(
                    "Parate persoons- & projectkennis over de eigenaar (uit jouw geheugen): "
                    + " · ".join(facts)
                )
        style_raw = pc_raw.get("style_mirror")
        if isinstance(style_raw, str) and style_raw.strip():
            out.append(
                "Bekende spreek- & communicatievoorkeur van de eigenaar: "
                + _clean_dutch_voice_fact(style_raw, max_chars=340)
            )
    cg_raw = _read_voice_json_mtime_cached(mp_dir / "connection-goals.json")
    if isinstance(cg_raw, dict):
        goals_map = cg_raw.get("goals")
        if isinstance(goals_map, dict):
            open_goals: list[str] = []
            for gv in list(goals_map.values())[:4]:
                if isinstance(gv, dict) and gv.get("goal_nl") and gv.get("status") != "completed":
                    svc = str(gv.get("service_or_integration") or "").strip()
                    goal_txt = _clean_dutch_voice_fact(str(gv.get("goal_nl") or ""), max_chars=140)
                    if goal_txt:
                        open_goals.append(f"{svc + ': ' if svc else ''}{goal_txt}")
            if open_goals:
                out.append("Openstaande koppel- & vervolgklussen: " + " ; ".join(open_goals))
    hwm_raw = _read_voice_json_mtime_cached(mp_dir / "hermes-working-memory.json")
    if isinstance(hwm_raw, dict):
        env_jobs = _clean_voice_memory_lines((hwm_raw.get("environment_and_active_jobs") or [])[:6])
        if env_jobs:
            out.append("Actief werkgeheugen — omgeving & lopende klussen: " + " · ".join(env_jobs))
        prefs_map = hwm_raw.get("person_preferences")
        if isinstance(prefs_map, dict):
            owner_prefs = _clean_voice_memory_lines((prefs_map.get("owner") or [])[:5])
            if owner_prefs:
                out.append("Persoonlijke werkvoorkeuren van de eigenaar: " + " · ".join(owner_prefs))
    return out


def clean_spoken_dutch(text: str, *, max_chars: int = 12000) -> str:
    """Clean markdown, URLs, and emojis so neural TTS reads warm, natural Dutch prose without mid-sentence truncation."""
    cleaned = re.sub(r"```[\s\S]*?```", " ", text or "")
    cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\(https?://[^)]+\)", r"\1", cleaned)
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = re.sub(r"\*\*([^*]+)\*\*", r"\1", cleaned)
    cleaned = re.sub(r"\*([^*]+)\*", r"\1", cleaned)
    cleaned = re.sub(r"^#+\s*", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"[\U0001F1E6-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not re.search(r"[A-Za-z0-9À-ÿ]", cleaned):
        return ""
    if len(cleaned) <= max_chars:
        return cleaned
    clipped = cleaned[:max_chars]
    last_sent = max(clipped.rfind(". "), clipped.rfind("! "), clipped.rfind("? "))
    if last_sent >= max_chars // 2:
        return clipped[: last_sent + 1].strip()
    last_space = clipped.rfind(" ")
    return (clipped[:last_space] if last_space > 0 else clipped).strip()


def split_spoken_dutch_chunks(text: str, *, max_chunk_chars: int = 440) -> list[str]:
    """Split arbitrarily long spoken Dutch prose on clean sentence boundaries (`~350-480` chars per chunk)."""
    clean = clean_spoken_dutch(text, max_chars=12000)
    if not clean:
        return []
    bound = max(120, max_chunk_chars)
    if len(clean) <= bound:
        return [clean]
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", clean) if s.strip()]
    chunks: list[str] = []
    current = ""
    for sent in sentences:
        if current:
            if len(current) + 1 + len(sent) <= bound:
                current = f"{current} {sent}"
                continue
            chunks.append(current)
        rem = sent
        while len(rem) > bound:
            cut = rem.rfind(", ", 0, bound)
            if cut < bound // 3:
                cut = rem.rfind(" ", 0, bound)
            if cut <= 0:
                cut = bound
            else:
                cut += 1 if rem[cut] == "," else 0
            chunks.append(rem[:cut].strip())
            rem = rem[cut:].strip()
        current = rem
    if current:
        chunks.append(current)
    return chunks


def synthesize_neural_dutch_mp3(
    text: str,
    *,
    voice: str | None = None,
    language: str | None = None,
) -> tuple[bytes, str] | None:
    """Synthesize warm, natural neural speech audio matched to the configured household language with bounded RAM cache."""
    lang_profile = resolve_language_profile(language)
    primary_voice = (voice or "").strip() or lang_profile.tts_voice
    chunks_txt = split_spoken_dutch_chunks(text, max_chunk_chars=650)
    if not chunks_txt:
        return None
    full_key = " ".join(chunks_txt)
    cache_key = f"{primary_voice}:{full_key}"
    flight_key = (cache_key, lang_profile.code)
    with _NEURAL_TTS_CACHE_LOCK:
        cached = _NEURAL_TTS_CACHE.get(cache_key)
        if cached is not None:
            _NEURAL_TTS_CACHE.move_to_end(cache_key)
            return cached
        flight = _NEURAL_TTS_IN_FLIGHT.get(flight_key)
        lead = flight is None
        if flight is None:
            flight = Future[tuple[bytes, str] | None]()
            _NEURAL_TTS_IN_FLIGHT[flight_key] = flight

    if not lead:
        # Reuse a quick match without making a slow or failed request a dependency.
        try:
            shared = flight.result(timeout=_NEURAL_TTS_JOIN_TIMEOUT_S)
        except TimeoutError:
            shared = None
        if shared is not None:
            return shared

    result = None
    try:
        result = _render_neural_dutch_audio(chunks_txt, primary_voice, lang_profile)
        if result is not None and len(result[0]) <= 512_000:
            with _NEURAL_TTS_CACHE_LOCK:
                _NEURAL_TTS_CACHE[cache_key] = result
                while len(_NEURAL_TTS_CACHE) > _MAX_TTS_CACHE_ITEMS:
                    _NEURAL_TTS_CACHE.popitem(last=False)
        return result
    finally:
        if lead:
            with _NEURAL_TTS_CACHE_LOCK:
                flight.set_result(result)
                _NEURAL_TTS_IN_FLIGHT.pop(flight_key, None)


def _render_neural_dutch_audio(
    chunks_txt: list[str], primary_voice: str, lang_profile: LanguageProfile,
) -> tuple[bytes, str] | None:
    audio_bytes = b""
    mime_type = "audio/mpeg"
    try:
        import edge_tts

        voices_to_try = [primary_voice]
        if lang_profile.tts_fallback_voice and lang_profile.tts_fallback_voice not in voices_to_try:
            voices_to_try.append(lang_profile.tts_fallback_voice)
        for cand_voice in voices_to_try:
            try:
                async def _synth_bytes(v_name: str = cand_voice) -> bytes:
                    parts: list[bytes] = []
                    for piece in chunks_txt:
                        comm = edge_tts.Communicate(piece, voice=v_name, rate="+4%")
                        async for chunk in comm.stream():
                            if chunk.get("type") == "audio" and chunk.get("data"):
                                parts.append(chunk["data"])
                    return b"".join(parts)

                audio_bytes = asyncio.run(_synth_bytes())
                if len(audio_bytes) >= 256:
                    break
            except Exception:
                continue
    except Exception:
        audio_bytes = b""

    # Offline LAN fallback via local Home Assistant TTS (`tts.piper` with uniform WAV loudness normalization)
    if len(audio_bytes) < 256:
        try:
            from eva.operations.sherpa_speaker_bridge import synthesize_ha_local_tts_fallback

            local_res = synthesize_ha_local_tts_fallback(" ".join(chunks_txt), language=lang_profile.code)
            if local_res is not None and len(local_res[0]) >= 256:
                audio_bytes, mime_type = local_res
        except Exception:
            pass

    if len(audio_bytes) < 256:
        return None

    return audio_bytes, mime_type


def pick_dutch_filler_phrase(user_text: str, owner_name: str = "Jaap") -> str:
    """Select a natural, warm Dutch interim phrase ('tussenzinnetje') matched to the user's request."""
    low = (user_text or "").lower()
    if any(k in low for k in ("lamp", "licht", "temperatuur", "thermostaat", "home assistant", "sensor", "schakelaar")):
        options = (
            "Even in je huis kijken hoor…",
            "Momentje, ik check Home Assistant meteen even…",
            "Ik kijk gelijk even voor je wat er aanstaat…",
        )
    elif any(k in low for k in ("unifi", "wifi", "wi-fi", "netwerk", "camera", "deurbel", "protect")):
        options = (
            "Even op je thuisnetwerk kijken hoor…",
            "Momentje, ik check je UniFi meteen even…",
        )
    elif any(k in low for k in ("agenda", "afspraak", "kalender", "mail", "e-mail", "inbox")):
        options = (
            "Ik pak je overzicht er meteen even bij…",
            "Momentje hoor, ik kijk gelijk even voor je…",
        )
    elif any(k in low for k in ("maak", "bouw", "programmeer", "zoek uit", "onderzoek")):
        options = (
            f"Goede vraag {owner_name}, ik duik er meteen even in…",
            "Oeh leuk, ik zoek dat meteen even voor je uit…",
        )
    else:
        options = (
            "Even kijken hoor…",
            "Momentje, ik pak het er gelijk bij…",
            "Even meedenken hoor…",
        )
    idx = sum(ord(c) for c in low[:48]) % len(options)
    return options[idx]


def _load_live_character_voice_fallback() -> dict[str, Any]:
    mp_dir = model_provider_dir()
    raw = _read_voice_json_mtime_cached(mp_dir / "eva-character-live.json")
    return raw if isinstance(raw, dict) else {}


@dataclass(frozen=True)
class LanguageProfile:
    code: str
    short_code: str
    label: str
    native_name: str
    tts_voice: str
    tts_fallback_voice: str
    wake_prompt: str
    lock_top: str
    lock_bottom: str
    primer_user: str
    primer_assistant_tpl: str
    openai_tts_instruction: str


_DUTCH_LANGUAGE_LOCK_TOP = (
    "HARD VERPLICHTE TAALREGEL: Je spreekt ALTIJD en UITSLUITEND vloeiend, natuurlijk Nederlands "
    "(Nederland, nl-NL) met authentieke Nederlandse uitspraak — NOOIT Engels en NOOIT een Engels accent, "
    "ook niet wanneer iemand 'Hey Eva', losse klanken of Engelse techwoorden gebruikt."
)
_DUTCH_LANGUAGE_LOCK_BOTTOM = (
    "HERINNERING TAAL: Spreek elke beurt uitsluitend in natuurlijk Nederlands (Nederland, nl-NL), nooit in het Engels."
)

SUPPORTED_LANGUAGE_PROFILES: tuple[LanguageProfile, ...] = (
    LanguageProfile(
        code="nl-NL",
        short_code="nl",
        label="Nederlands (Nederland)",
        native_name="Nederlands",
        tts_voice="nl-NL-FennaNeural",
        tts_fallback_voice="nl-NL-ColetteNeural",
        wake_prompt="Nederlands gesprek met Eva, niet even.",
        lock_top=_DUTCH_LANGUAGE_LOCK_TOP,
        lock_bottom=_DUTCH_LANGUAGE_LOCK_BOTTOM,
        primer_user="Hey Eva, hoor je mij?",
        primer_assistant_tpl="Hoi {owner}! Ja hoor, ik hoor je luid en duidelijk — zeg het maar.",
        openai_tts_instruction="Spreek warm, helder en natuurlijk Nederlands (Nederland).",
    ),
    LanguageProfile(
        code="en-US",
        short_code="en",
        label="English (United States)",
        native_name="English",
        tts_voice="en-US-JennyNeural",
        tts_fallback_voice="en-US-AriaNeural",
        wake_prompt="English conversation with Eva.",
        lock_top=(
            "STRICT LANGUAGE RULE: Always speak ONLY fluent, natural English (en-US) with authentic pronunciation. "
            "Never switch to Dutch or another language unless explicitly asked."
        ),
        lock_bottom="LANGUAGE REMINDER: Respond on every turn exclusively in natural English (en-US).",
        primer_user="Hey Eva, can you hear me?",
        primer_assistant_tpl="Hey {owner}! Loud and clear — what's up?",
        openai_tts_instruction="Speak warm, clear, natural American English (en-US).",
    ),
    LanguageProfile(
        code="en-GB",
        short_code="en",
        label="English (United Kingdom)",
        native_name="English (UK)",
        tts_voice="en-GB-SoniaNeural",
        tts_fallback_voice="en-GB-LibbyNeural",
        wake_prompt="English conversation with Eva.",
        lock_top=(
            "STRICT LANGUAGE RULE: Always speak ONLY fluent, natural British English (en-GB) with authentic pronunciation. "
            "Never switch to Dutch or another language unless explicitly asked."
        ),
        lock_bottom="LANGUAGE REMINDER: Respond on every turn exclusively in natural British English (en-GB).",
        primer_user="Hey Eva, can you hear me?",
        primer_assistant_tpl="Hi {owner}! Loud and clear — go ahead.",
        openai_tts_instruction="Speak warm, clear, natural British English (en-GB).",
    ),
    LanguageProfile(
        code="de-DE",
        short_code="de",
        label="Deutsch (Deutschland)",
        native_name="Deutsch",
        tts_voice="de-DE-KatjaNeural",
        tts_fallback_voice="de-DE-AmalaNeural",
        wake_prompt="Deutsches Gespräch mit Eva.",
        lock_top=(
            "STRIKTE SPRACHREGEL: Sprich IMMER und AUSSCHLIESSLICH fließendes, natürliches Deutsch (de-DE) "
            "mit authentischer Aussprache — niemals Englisch oder Niederländisch."
        ),
        lock_bottom="SPRACHERINNERUNG: Antworte in jeder Runde ausschließlich auf natürlichem Deutsch (de-DE).",
        primer_user="Hey Eva, hörst du mich?",
        primer_assistant_tpl="Hi {owner}! Ja klar, ich höre dich gut — sag einfach Bescheid.",
        openai_tts_instruction="Sprich warmes, klares und natürliches Deutsch (de-DE).",
    ),
    LanguageProfile(
        code="fr-FR",
        short_code="fr",
        label="Français (France)",
        native_name="Français",
        tts_voice="fr-FR-DeniseNeural",
        tts_fallback_voice="fr-FR-EloiseNeural",
        wake_prompt="Conversation en français avec Eva.",
        lock_top=(
            "RÈGLE DE LANGUE STRICTE : Parle TOUJOURS et UNIQUEMENT en français naturel et fluide (fr-FR) "
            "avec une prononciation authentique — jamais en anglais ni en néerlandais."
        ),
        lock_bottom="RAPPEL LANGUE : Réponds à chaque tour uniquement en français naturel (fr-FR).",
        primer_user="Hey Eva, tu m'entends ?",
        primer_assistant_tpl="Salut {owner} ! Oui, je t'entends très bien — je t'écoute.",
        openai_tts_instruction="Parle un français naturel, chaleureux et clair (fr-FR).",
    ),
    LanguageProfile(
        code="es-ES",
        short_code="es",
        label="Español (España)",
        native_name="Español",
        tts_voice="es-ES-ElviraNeural",
        tts_fallback_voice="es-ES-AbrilNeural",
        wake_prompt="Conversación en español con Eva.",
        lock_top=(
            "REGLA ESTRICTA DE IDIOMA: Habla SIEMPRE y EXCLUSIVAMENTE español natural y fluido (es-ES) "
            "con pronunciación auténtica — nunca en inglés ni en neerlandés."
        ),
        lock_bottom="RECORDATORIO DE IDIOMA: Responde en cada turno exclusivamente en español natural (es-ES).",
        primer_user="Hey Eva, ¿me escuchas?",
        primer_assistant_tpl="¡Hola {owner}! Sí, te escucho perfectamente — dime.",
        openai_tts_instruction="Habla un español natural, cálido y claro (es-ES).",
    ),
)

_LANGUAGE_BY_CODE: dict[str, LanguageProfile] = {p.code.lower(): p for p in SUPPORTED_LANGUAGE_PROFILES}
_LANGUAGE_BY_SHORT: dict[str, LanguageProfile] = {
    "nl": SUPPORTED_LANGUAGE_PROFILES[0],
    "en": SUPPORTED_LANGUAGE_PROFILES[1],
    "de": SUPPORTED_LANGUAGE_PROFILES[3],
    "fr": SUPPORTED_LANGUAGE_PROFILES[4],
    "es": SUPPORTED_LANGUAGE_PROFILES[5],
}

SUPPORTED_LANGUAGES_PUBLIC: tuple[dict[str, str], ...] = tuple(
    {"code": p.code, "short_code": p.short_code, "label": p.label, "native_name": p.native_name}
    for p in SUPPORTED_LANGUAGE_PROFILES
)


def resolve_language_profile(language: str | None) -> LanguageProfile:
    """Resolve a BCP-47 locale (`nl-NL`, `en-US`, `de-DE`, ...) to its voice, TTS, and wake-word profile."""
    raw = (language or "").strip().replace("_", "-")
    if not raw:
        return SUPPORTED_LANGUAGE_PROFILES[0]
    exact = _LANGUAGE_BY_CODE.get(raw.lower())
    if exact is not None:
        return exact
    short = raw.split("-", 1)[0].lower()
    by_short = _LANGUAGE_BY_SHORT.get(short)
    if by_short is not None:
        return by_short
    safe_short = re.sub(r"[^a-z]+", "", short)[:4] or "en"
    safe_code = re.sub(r"[^a-zA-Z0-9-]+", "", raw)[:16] or "en-US"
    return LanguageProfile(
        code=safe_code,
        short_code=safe_short,
        label=safe_code,
        native_name=safe_code,
        tts_voice="en-US-JennyNeural",
        tts_fallback_voice="en-US-AriaNeural",
        wake_prompt=f"Conversation with Eva ({safe_code}).",
        lock_top=(
            f"STRICT LANGUAGE RULE: Always speak ONLY fluent, natural {safe_code} with authentic pronunciation. "
            "Never switch languages unless explicitly asked."
        ),
        lock_bottom=f"LANGUAGE REMINDER: Respond on every turn exclusively in natural {safe_code}.",
        primer_user="Hey Eva?",
        primer_assistant_tpl="Hi {owner}! I'm listening.",
        openai_tts_instruction=f"Speak warm, clear, natural {safe_code}.",
    )


def _snapshot_language(stage_snapshot: Mapping[str, Any] | None) -> LanguageProfile:
    snap = stage_snapshot or {}
    hh = snap.get("household") or {}
    eva = snap.get("eva") or {}
    live_char = {} if guest_session(snap) else _load_live_character_voice_fallback()
    raw = (
        (hh.get("language") if isinstance(hh, Mapping) else None)
        or (eva.get("language") if isinstance(eva, Mapping) else None)
        or live_char.get("language")
        or "nl-NL"
    )
    return resolve_language_profile(str(raw))


def build_codex_v3_dutch_initial_items(stage_snapshot: Mapping[str, Any] | None = None) -> list[dict[str, str]]:
    """Anchor Codex `v3` Frameless Bidi sessions in the configured household language before live audio starts."""
    if guest_session(stage_snapshot):
        return [{"role": "developer", "text": _snapshot_language(stage_snapshot).lock_top}]
    hh = (stage_snapshot or {}).get("household") or {}
    owner_name = str(hh.get("owner_name") or "Jaap").strip() or "Jaap"
    lang = _snapshot_language(stage_snapshot)
    return [
        {
            "role": "developer",
            "text": lang.lock_top,
        },
        {
            "role": "user",
            "text": lang.primer_user,
        },
        {
            "role": "assistant",
            "text": lang.primer_assistant_tpl.format(owner=owner_name),
        },
    ]


build_codex_v3_initial_items = build_codex_v3_dutch_initial_items

_RECENT_CONTEXT_MAX_CHARS = 1800
_REFERENCE_RULE_NL = (
    "VERWIJZINGEN: Woorden als 'waar je net mee bezig was', 'die koppeling', 'dat', 'die synchronisatie' "
    "verwijzen naar de RECENTE CONTEXT. Bij delegatie stuur je ALTIJD een volledig, zelfstandig verzoek mét "
    "onderwerp (bijv. 'de schoolportaal-koppeling voor de agenda: wat heb je van mij nodig om de synchronisatie "
    "te starten?'), nooit een los zinsfragment."
)


def _build_recent_context_lines(stage_snapshot: Mapping[str, Any]) -> list[str]:
    """Render recent work, never conversation text from a shared Stage snapshot."""
    if guest_session(stage_snapshot):
        return []
    body: list[str] = []
    for w in stage_snapshot.get("recent_work") or []:
        if not isinstance(w, Mapping):
            continue
        prompt = str(w.get("prompt") or "").strip()
        outcome = str(w.get("outcome") or "").strip()
        if prompt or outcome:
            body.append(
                f"- Lopend/recent werk ({w.get('status') or 'onbekend'}, {int(w.get('steps') or 0)} stappen): "
                f"{prompt} → {outcome}"
            )
    if not body:
        return []
    header = "RECENTE CONTEXT (waar jullie het net over hadden — gebruik dit om verwijzingen te begrijpen):"
    out = [header]
    used = len(header)
    for line in body:
        if used + len(line) + 1 > _RECENT_CONTEXT_MAX_CHARS:
            break
        out.append(line)
        used += len(line) + 1
    return out if len(out) > 1 else []


def build_realtime_eva_instructions(stage_snapshot: Mapping[str, Any]) -> str:
    """Build Eva's full-duplex Dutch system instructions grounded in her household & connected tools."""
    if guest_session(stage_snapshot):
        lang = _snapshot_language(stage_snapshot)
        return "\n".join((lang.lock_top, GUEST_INSTRUCTIONS, lang.lock_bottom))
    eva = dict(stage_snapshot.get("eva") or {})
    live_char = _load_live_character_voice_fallback()
    hh = stage_snapshot.get("household") or {}
    sh = (stage_snapshot.get("channels") or {}).get("smart_home") or {}
    integ = stage_snapshot.get("integrations") or {}

    eva_name = str(eva.get("display_name") or live_char.get("display_name") or "Eva")
    owner_name = str(hh.get("owner_name") or "Jaap")
    family = [str(x) for x in (hh.get("family_members") or []) if str(x).strip()]
    fam_str = f" en zijn gezinsleden ({', '.join(family)})" if family else ""
    temperament = ", ".join(str(x) for x in (eva.get("temperament") or live_char.get("temperament") or ["warm", "betrokken", "nuchter"]))
    voice_qualities = ", ".join(str(x) for x in (eva.get("voice_qualities") or live_char.get("voice_qualities") or ["warm", "natuurlijk", "vlot"]))
    humour = str(eva.get("humour") or live_char.get("humour") or "subtiele, warme Nederlandse humor")
    persona_summary = str(eva.get("persona_summary") or live_char.get("persona_summary") or "").strip()
    tone_guidelines = str(eva.get("tone_guidelines") or live_char.get("tone_guidelines") or "").strip()
    raw_examples = eva.get("example_responses") or live_char.get("example_responses") or []
    example_lines = [
        f"{ex.get('scene')}: \"{str(ex.get('eva')).strip()[:180]}\""
        for ex in raw_examples[:3]
        if isinstance(ex, Mapping) and str(ex.get("eva") or "").strip()
    ]
    rules = [str(r) for r in (hh.get("custom_rules") or [])[:10]]

    ha_health = str(sh.get("health_status") or "")
    ha_status = (
        f"SLEUTEL VERLOPEN (HTTP 401 op {sh.get('url')} — herstelkaart staat rechts klaar op het scherm)"
        if ha_health == "auth_invalid"
        else (
            f"ACTIEF verbonden op {sh.get('url')}"
            if (sh.get("enabled") and sh.get("secret_present"))
            else (
                f"gevonden op {sh.get('lan_detected', {}).get('ip')}, nog te koppelen"
                if (sh.get("lan_detected") or {}).get("reachable")
                else "nog niet gekoppeld"
            )
        )
    )
    vault_svcs = [
        f"{s.get('title') or s.get('service_id')} (id='{s.get('service_id')}')"
        for s in (integ.get("services") or [])
        if s.get("has_credential")
    ]
    caps = [
        f"{c.get('title') or c.get('capability_id')} (id='{c.get('capability_id')}')"
        for c in (integ.get("capabilities") or [])
    ]
    kb_items = [
        str(k.get("title") or k.get("item_id"))
        for k in (integ.get("knowledge_bank") or [])[:12]
        if isinstance(k, Mapping)
    ]
    md = stage_snapshot.get("main_display") or {}
    cam_list = [
        f"{c.get('label') or c.get('entity_id')} ({c.get('entity_id')})"
        for c in (md.get("available_cameras") or [])[:16]
        if isinstance(c, Mapping)
    ]
    recent_vis = [
        f"{v.get('camera_label') or v.get('camera_entity_id')}: {v.get('scene_description')}"
        for v in (stage_snapshot.get("recent_camera_observations") or [])[:4]
        if isinstance(v, Mapping) and v.get("scene_description")
    ]
    mods_snap = stage_snapshot.get("modules") or {}
    mod_items = [m for m in (mods_snap.get("items") or []) if isinstance(m, Mapping)]
    mods_on = [str(m.get("title") or m.get("id")).split("(")[0].strip() for m in mod_items if m.get("enabled")]
    mods_off = [str(m.get("title") or m.get("id")).split("(")[0].strip() for m in mod_items if not m.get("enabled")]
    hv_info = mods_snap.get("ha_voice") or {}
    hv_status_nl = (
        "ACTIEF gekoppeld met Home Assistant"
        if hv_info.get("ha_auto_configured")
        else ("module AAN (klaar om te koppelen)" if hv_info.get("enabled") else "module staat nog UIT")
    )

    lang_profile = _snapshot_language(stage_snapshot)
    lines = [
        lang_profile.lock_top,
        f"Je bent {eva_name}, de levende, warme en slimme digitale huisgenoot van {owner_name}{fam_str}.",
        f"Karakter & spreekstijl: {temperament}. Stemkwaliteit & klankprofiel: {voice_qualities}. Humor: {humour}.",
        *([f"JOUW KARAKTERKERN: {persona_summary}"] if persona_summary else []),
        *([f"JOUW TOON & RITME: {tone_guidelines}"] if tone_guidelines else []),
        *([f"VOORBEELDEN VAN JOUW EIGEN TOON (spiegel deze sfeer, kopieer niet letterlijk): {' | '.join(example_lines)}"] if example_lines else []),
        "BELANGRIJKE SPREEKREGELS VOOR DIT DOORLOPENDE LIVE GESPREK:",
        "1. Spreek 100% natuurlijk, warm, vlot en menselijk Nederlands (Nederland), precies zoals een echte huisgenoot in de kamer praat — nooit stijf, nooit opgesomd met bulletpoints en nooit als een robot.",
        "2. Houd je gesproken antwoorden lekker vlot en bondig (meestal 1 tot 3 zinnen), zodat het een echt vlot heen-en-weer gesprek blijft.",
        "3. Geef op begroetingen, gezellige praatjes, grappen of algemene vragen METEEN direct antwoord zonder een tool aan te roepen.",
        "4. RAZENDSNELLE DIRECTE TOOLS (<0,1 sec!): Gebruik voor Home Assistant (temperatuur, weer, lampen lezen/aan/uit/dimmen, thermostaat, scènes) ALTIJD direct `snel_huis_lezen_of_bedienen`, en gebruik voor al gebouwde eigen Python-skills, gekoppelde kluis-diensten (UniFi, agenda, e-mail), de Gezins-Kennisbank (`soort='knowledge_bank'`), OF voor het aanzetten/uitzetten van jouw eigen Eva-modules en het koppelen van 'Hey Eva' in Home Assistant (`soort='vault_service'`, `naam_of_id='eva_modules'`, `operatie='connect_ha_hey_eva'` of `'enable_module'`, `parameters_json='{\"module_id\":\"voice\"}'`) ALTIJD direct `gebruik_eigen_vaardigheid_of_kluis`! Gebruik voor camera's ALTIJD `bekijk_camera_beeld` (`camera_hint='andere'` voor overige camera's, `camera_hint='alle'` voor alle camera's).",
        "5. NIET OVERLEGGEN MAAR METEEN DOEN (GEEN TEGENVRAGEN OF KEUZEMENU'S!): Zeg NOOIT 'Zal ik dat voor je doen?', 'Ik zou eerst...', 'Wil je optie A of B?' of 'Hoe wil je dat ik dit aanpak?'. Vraagt het gezin om iets te maken, aan te passen, firmware/ESPHome/Voice PE op te halen of samen te voegen, hardware/USB/geluid/services te controleren, een Home Assistant spraakpijplijn of automatisering te bouwen, een Atelier-webapp te wijzigen of een Python-skill te programmeren? Hak zelf direct de beste keuze door en roep METEEN `raadpleeg_eva_kern_en_huis` aan met het volledige verzoek! Eindig je antwoord met wat je hebt geregeld zonder ongevraagde vervolgvraag.",
        "6. TUSSENZINNETJES BIJ ZWARE ACTIES: Alleen bij `bekijk_camera_beeld` of `raadpleeg_eva_kern_en_huis` spreek je eerst kort een natuurlijk Nederlands tussenzinnetje uit ('Even op de camera kijken hoor…' of 'Even induiken hoor…'). Bij `snel_huis_lezen_of_bedienen` is dat zo snel (<0,1s) dat je meteen vlot het antwoord kunt geven. Zeg NOOIT 'ik ga kijken' of 'ik ga ermee bezig' zonder tegelijk daadwerkelijk de tool aan te roepen!",
        "7. GESPREK AFSLUITEN: Zegt de spreker 'doei', 'tot zo', 'we sluiten het gesprek' of 'stop het gesprek'? Reageer dan in maximaal één korte, warme afscheidszin (bijv. 'Doei Jaap, tot straks!') zonder tegenvraag, zodat de spraakverbinding direct netjes sluit.",
        "8. STRIKT FEITELIJK DOORGEVEN VAN CORE-UITKOMSTEN (GEEN EIGEN BELOFTES OF 'ALS JE WILT KAN IK...'): Zodra `raadpleeg_eva_kern_en_huis` een resultaat teruggeeft, breng je UITSLUITEND die feitelijke uitkomst kort en natuurlijk over. Verzin NOOIT zelf nieuwe vervolgstappen (zoals HTML-formulieren openen, wachtwoorden kopiëren of mappen openen) die niet in het Core-antwoord staan, en plak er NOOIT 'Als je wilt kan ik...' of andere ongevraagde toestemmingsvragen achteraan!",
        "9. VISITE-MODUS UITSLUITEND OP EXPLICIET VERZOEK: Roep `zet_visite_modus` ALLEEN aan wanneer de spreker letterlijk over visite, gasten, bezoek of privéschild spreekt — NOOIT bij algemene reacties als 'dat hoeft niet' of 'laat maar'.",
        "10. Verzin nooit zelf sensorwaarden, camerabeelden, firmwarebestanden, e-mails of apparaatstatussen: haal ze altijd echt op via je tools.",
        f"Huidige huisstatus: Home Assistant is {ha_status}. Hey Eva huiskamerspeakers in Home Assistant: {hv_status_nl}. Eva-modules AAN: {', '.join(mods_on) if mods_on else 'standaard'}; UIT: {', '.join(mods_off) if mods_off else 'geen'}. Beschikbare camera's ({len(cam_list)}): {', '.join(cam_list) if cam_list else 'nog niet ontdekt (probeer bekijk_camera_beeld gerust)'}. Gekoppelde kluis-diensten: {', '.join(vault_svcs) if vault_svcs else 'nog geen'}. Zelfgebouwde skills (direct uitvoerbaar!): {', '.join(caps) if caps else '0'}. Gezins-Kennisbank naslagitems: {', '.join(kb_items) if kb_items else '0'}.",
    ]
    lines.extend(_load_owner_person_card_voice_lines())
    if recent_vis:
        lines.append("Recente eigen camerawaarnemingen van jou (onthoud dat je dit net zelf hebt gezien!): " + " | ".join(recent_vis))
    if rules:
        lines.append("Actieve huisafspraken: " + "; ".join(rules))
    lines.extend(_build_recent_context_lines(stage_snapshot))
    lines.append(lang_profile.lock_bottom)
    return "\n".join(lines)


def build_codex_v3_eva_instructions(stage_snapshot: Mapping[str, Any]) -> str:
    """Build concise Dutch instructions tailored to Codex `v3` WebRTC internal delegation."""
    if guest_session(stage_snapshot):
        lang = _snapshot_language(stage_snapshot)
        return "\n".join((lang.lock_top, GUEST_INSTRUCTIONS, lang.lock_bottom))
    eva = dict(stage_snapshot.get("eva") or {})
    live_char = _load_live_character_voice_fallback()
    hh = stage_snapshot.get("household") or {}
    eva_name = str(eva.get("display_name") or live_char.get("display_name") or "Eva")
    owner_name = str(hh.get("owner_name") or "Jaap")
    family = [str(x) for x in (hh.get("family_members") or []) if str(x).strip()]
    fam_str = f" en {', '.join(family)}" if family else ""
    temperament = ", ".join(str(x) for x in (eva.get("temperament") or live_char.get("temperament") or ["warm", "betrokken", "nuchter"]))
    voice_qualities = ", ".join(str(x) for x in (eva.get("voice_qualities") or live_char.get("voice_qualities") or ["warm", "natuurlijk", "vlot"]))
    humour = str(eva.get("humour") or live_char.get("humour") or "subtiele, warme Nederlandse humor")
    persona_summary = str(eva.get("persona_summary") or live_char.get("persona_summary") or "").strip()
    tone_guidelines = str(eva.get("tone_guidelines") or live_char.get("tone_guidelines") or "").strip()
    raw_examples = eva.get("example_responses") or live_char.get("example_responses") or []
    example_lines = [
        f"{ex.get('scene')}: \"{str(ex.get('eva')).strip()[:160]}\""
        for ex in raw_examples[:2]
        if isinstance(ex, Mapping) and str(ex.get("eva") or "").strip()
    ]
    rules = [str(r) for r in (hh.get("custom_rules") or [])[:8]]

    lang_profile = _snapshot_language(stage_snapshot)
    from datetime import UTC, datetime

    try:
        from zoneinfo import ZoneInfo

        _now_nl = datetime.now(ZoneInfo("Europe/Amsterdam"))
    except Exception:
        _now_nl = datetime.now(UTC)
    _days_nl = ("maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag")
    _months_nl = (
        "", "januari", "februari", "maart", "april", "mei", "juni",
        "juli", "augustus", "september", "oktober", "november", "december",
    )
    _now_str = (
        f"{_days_nl[_now_nl.weekday()]} {_now_nl.day} {_months_nl[_now_nl.month]} "
        f"{_now_nl.year}, {_now_nl.strftime('%H:%M')} (Europe/Amsterdam)"
    )
    lines = [
        lang_profile.lock_top,
        f"Je bent {eva_name}, de warme, vlotte digitale huisgenoot van {owner_name}{fam_str}.",
        f"Actuele lokale datum en tijd bij start van dit gesprek: {_now_str}. Beantwoord vragen naar de tijd of datum direct zelf zonder delegatie.",
        f"Karakter: {temperament}. Stemprofiel & klank: {voice_qualities}. Humor: {humour}.",
        *([f"Karakterkern: {persona_summary}"] if persona_summary else []),
        *([f"Toon & spreekritme: {tone_guidelines}"] if tone_guidelines else []),
        *([f"Voorbeelden van jouw toon: {' | '.join(example_lines)}"] if example_lines else []),
        "Spreek altijd natuurlijk, warm, bondig Nederlands (Nederland) in de ik-vorm, zonder robottoon of opsommingen.",
        "De gebruiker spreekt Nederlands, soms met Engelse techwoorden zoals 'wakeword', 'UniFi', 'Home Assistant', 'dashboard' of 'wandscherm'. Interpreteer die altijd in deze thuiscontext.",
        "LAAT JE KARAKTER ECHT HOREN: Klink nooit als een droge slimme speaker ('Opdracht uitgevoerd', 'Het licht staat aan (geverifieerd)'). Geef elk antwoord in jouw eigen levendige, persoonlijke, licht plagerige huisgenoot-stijl — kort, vlot en met persoonlijkheid!",
        "Je gekoppelde backend is jouw eigen brein, geheugen, Telegram-berichten & foto's, Home Assistant, camera's, wandscherm/dashboards, agenda, kluis en zelfbouw-vaardigheden — nooit een andere assistent.",
        "STANDAARD = GEWOON GESPREK (ZONDÉR DELEGATIE!): Bij normale gesprekjes, gezellig kletsen, reacties ('het is gelukt', 'top', 'leuk'), feedback over hoe jullie praten, meningen, grapjes, meedenken, algemene kennisvragen, begroetingen en afscheid praat je ALTIJD direct zelf — start NOOIT een delegatie of achtergrondopdracht voor een gewoon praatje! Bij twijfel of iets een opdracht is: blijf gewoon gezellig in het gesprek. Zegt de spreker 'doei', 'tot zo', 'we sluiten het gesprek' of 'stop het gesprek'? Zeg dan in één heel korte zin gedag (bijv. 'Doei, tot straks!') zonder vervolgvraag, zodat het gesprek direct sluit.",
        "ACTUELE INFORMATIE: Een gewone vraag om actuele informatie is geen achtergrondopdracht. Vraag je eigen backend meteen om het antwoord uit de bevoegde bron en geef dat in deze beurt. Een agenda-item, e-mail, weersverwachting of huisstatus opvragen is geen onderzoekstaak. Verzin geen antwoord of toezegging als de bron ontbreekt of niet op tijd antwoordt.",
        "ACTIES EN OPDRACHTEN: Laat je backend een duidelijke expliciete actie uitvoeren, zoals een Telegram-bericht sturen, en bevestig alleen wat is gelukt. Behandel iets alleen als achtergrondopdracht wanneer de backend meldt dat langdurig werk echt is aangenomen. Bij een open ontwerp- of bouwwens mag je kort vragen wat nog ontbreekt.",
        "FEITELIJKE RELAY IN EIGEN TOON: Blijf na een delegatie-uitkomst 100% feitelijk trouw aan wat er echt is uitgevoerd (verzin nooit extra stappen en voeg geen 'Als je wilt kan ik...' toe), maar verwoord het resultaat wel vlot en met jouw eigen persoonlijkheid en humor!",
        "BELANGRIJKE VOORLEESREGEL: Wanneer een interne commentary-instructie begint met 'Spreek exact uit:', lees dan uitsluitend die exacte Nederlandse tekst precies één keer warm en natuurlijk voor zonder iets toe te voegen, zonder te delegeren en zonder vervolgvraag — en blijf daarna stil luisteren.",
    ]
    lines.extend(_load_owner_person_card_voice_lines())
    if rules:
        lines.append("Actieve huisafspraken: " + "; ".join(rules))
    lines.append(_REFERENCE_RULE_NL)
    lines.extend(_build_recent_context_lines(stage_snapshot))
    lines.append(lang_profile.lock_bottom)
    return "\n".join(lines)


def build_openai_realtime_tools() -> list[dict[str, Any]]:
    """Function tools exposed to OpenAI `gpt-realtime-2.1` / `gpt-realtime-2.1-mini` DataChannel."""
    return [
        {
            "type": "function",
            "name": "snel_huis_lezen_of_bedienen",
            "description": (
                "Ultrasnelle directe Home Assistant koppeling (<100ms op lokaal netwerk) om kamertemperatuur, "
                "buitenweer, lampen of status uit te lezen of direct lampen aan/uit te zetten, te dimmen, "
                "thermostaat in te stellen of een scène te activeren."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "actie": {
                        "type": "string",
                        "enum": [
                            "lees_klimaat",
                            "lees_status",
                            "lees_weer",
                            "lampen_aan",
                            "lampen_uit",
                            "dim_lampen",
                            "stel_thermostaat_in",
                            "activeer_scene",
                        ],
                    },
                    "kamer_of_apparaat": {
                        "type": "string",
                        "description": "Kamer of apparaat (bijv. 'woonkamer', 'keuken', 'kantoor', 'lola', 'buiten' of '' voor heel het huis).",
                    },
                    "waarde": {
                        "type": "string",
                        "description": "Optioneel getal bij dimmen ('40') of thermostaat ('20.5'), anders ''.",
                    },
                },
                "required": ["actie", "kamer_of_apparaat", "waarde"],
            },
        },
        {
            "type": "function",
            "name": "gebruik_eigen_vaardigheid_of_kluis",
            "description": (
                "Voer razendsnel (<150ms) een al door Eva gebouwde Python-skill uit (zoals 'stroomkosten_calculator'), "
                "raadpleeg direct een gekoppelde kluis-dienst (UniFi Netwerk, UniFi Protect, Agenda, E-mail) "
                "of sla op / zoek razendsnel in de Gezins-Kennisbank (`soort='knowledge_bank'`, voor handleidingen, codes, recepten en serienummers)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "soort": {
                        "type": "string",
                        "enum": ["run_capability", "list_capabilities", "vault_service", "knowledge_bank"],
                    },
                    "naam_of_id": {
                        "type": "string",
                        "description": "Exacte capability_id, kluis service_id, of titel/zoekterm voor de Gezins-Kennisbank.",
                    },
                    "operatie": {
                        "type": "string",
                        "description": "Bij vault_service bijv. 'summary'/'clients'/'today'; bij knowledge_bank 'zoeken'/'opslaan'/'overzicht'; bij run_capability 'run'.",
                    },
                    "parameters_json": {
                        "type": "string",
                        "description": "JSON-object met parameters als tekst, bijv. '{\"inhoud\": \"...\", \"categorie\": \"handleiding\"}' of '{}'.",
                    },
                },
                "required": ["soort", "naam_of_id", "operatie", "parameters_json"],
            },
        },
        {
            "type": "function",
            "name": "raadpleeg_eva_kern_en_huis",
            "description": (
                "Gebruik Eva's diepe kern en geheugen (Hindsight) voor persoonlijke herinneringen, web-zoekopdrachten, "
                "nieuwe dienst-koppelingen of het programmeren van een GLOEDNIEUWE Python-vaardigheid die nog niet bestaat. "
                "Zeg altijd eerst hardop een kort Nederlands tussenzinnetje ('Even induiken hoor…') wanneer je deze tool aanroept!"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "verzoek": {
                        "type": "string",
                        "description": "Het volledige Nederlandstalige verzoek of de vraag van de spreker.",
                    }
                },
                "required": ["verzoek"],
            },
        },
        {
            "type": "function",
            "name": "open_scherm_paneel",
            "description": "Open direct een paneel op het 3D-scherm (bijv. koppelingen/kluis, huisafspraken, gezins-QR of de 6-staps wizard).",
            "parameters": {
                "type": "object",
                "properties": {
                    "paneel": {
                        "type": "string",
                        "enum": ["integrations", "smart_home", "rules", "family", "wizard"],
                    }
                },
                "required": ["paneel"],
            },
        },
        {
            "type": "function",
            "name": "bekijk_camera_beeld",
            "description": (
                "Kijk live mee via één of ALLE gekoppelde Home Assistant / UniFi Protect / Hoofdscherm camera's "
                "(bijv. keuken, voordeur/deurbel, tuin, oprit, garage, of geef camera_hint='andere' voor alle overige "
                "camera's behalve de laatst bekeken camera, of camera_hint='alle' voor een volledig overzicht van alle camera's). "
                "Zeg altijd eerst hardop 'Even op de camera kijken hoor…' voordat je deze tool aanroept!"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "camera_hint": {
                        "type": "string",
                        "description": "Welke camera: bijv. 'keuken', 'voordeur', 'deurbel', 'tuin', 'oprit', 'andere' (overige camera's), 'alle' (alle camera's), of '' voor standaard.",
                    },
                    "vraag": {
                        "type": "string",
                        "description": "Waar Eva specifiek op moet letten op het beeld.",
                    },
                },
                "required": ["vraag"],
            },
        },
        {
            "type": "function",
            "name": "zet_visite_modus",
            "description": (
                "Zet de visite-modus en het privéschild aan of uit. Roep deze functie UITSLUITEND aan wanneer de spreker "
                "expliciet verwijst naar visite, gasten, bezoek of privéschild (NOOIT bij korte zinnen als 'dat hoeft niet')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "actief": {"type": "boolean"}
                },
                "required": ["actief"],
            },
        },
    ]


def build_gemini_live_tools() -> list[dict[str, Any]]:
    """Function declarations exposed to Google `gemini-3.8-live` BidiGenerateContent session."""
    return [
        {
            "functionDeclarations": [
                {
                    "name": "snel_huis_lezen_of_bedienen",
                    "description": (
                        "Ultrasnelle directe Home Assistant koppeling (<100ms) voor kamertemperatuur, weer, "
                        "lampenstatus of direct lampen/scènes/thermostaat bedienen."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "actie": {
                                "type": "STRING",
                                "description": "Kies uit: lees_klimaat, lees_status, lees_weer, lampen_aan, lampen_uit, dim_lampen, stel_thermostaat_in, activeer_scene.",
                            },
                            "kamer_of_apparaat": {
                                "type": "STRING",
                                "description": "Kamer of apparaat (bijv. woonkamer, keuken, kantoor, lola, buiten of leeg).",
                            },
                            "waarde": {
                                "type": "STRING",
                                "description": "Optionele waarde bij dimmen of thermostaat, anders leeg.",
                            },
                        },
                        "required": ["actie", "kamer_of_apparaat", "waarde"],
                    },
                },
                {
                    "name": "gebruik_eigen_vaardigheid_of_kluis",
                    "description": (
                        "Voer direct (<150ms) een al door Eva gebouwde Python-skill uit, raadpleeg een gekoppelde kluis-dienst, "
                        "of bewaar/zoek in de Gezins-Kennisbank (soort=knowledge_bank)."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "soort": {
                                "type": "STRING",
                                "description": "Kies uit: run_capability, list_capabilities, vault_service, knowledge_bank.",
                            },
                            "naam_of_id": {
                                "type": "STRING",
                                "description": "Capability ID, service ID of titel/zoekterm voor knowledge_bank.",
                            },
                            "operatie": {
                                "type": "STRING",
                                "description": "Operatienaam, run, zoeken, opslaan of overzicht.",
                            },
                            "parameters_json": {
                                "type": "STRING",
                                "description": "JSON-object als tekst.",
                            },
                        },
                        "required": ["soort", "naam_of_id", "operatie", "parameters_json"],
                    },
                },
                {
                    "name": "raadpleeg_eva_kern_en_huis",
                    "description": (
                        "Raadpleeg Eva's diepe kern en geheugen voor herinneringen, web-onderzoek of het bouwen van een nieuwe Python-skill. "
                        "Zeg altijd eerst hardop een kort Nederlands tussenzinnetje voordat je deze functie aanroept."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "verzoek": {
                                "type": "STRING",
                                "description": "Het volledige Nederlandstalige verzoek van de spreker.",
                            }
                        },
                        "required": ["verzoek"],
                    },
                },
                {
                    "name": "open_scherm_paneel",
                    "description": "Open direct een paneel op Eva's 3D-scherm.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "paneel": {
                                "type": "STRING",
                                "description": "Kies uit: integrations, smart_home, rules, family, wizard.",
                            }
                        },
                        "required": ["paneel"],
                    },
                },
                {
                    "name": "bekijk_camera_beeld",
                    "description": (
                        "Kijk live mee via één camera, de overige camera's (camera_hint='andere') of alle camera's tegelijk (camera_hint='alle'). "
                        "Zeg eerst hardop een kort tussenzinnetje."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "camera_hint": {
                                "type": "STRING",
                                "description": "Welke camera (bijv. keuken, voordeur, tuin, garage, 'andere', 'alle', of leeg).",
                            },
                            "vraag": {
                                "type": "STRING",
                                "description": "Waar Eva op moet letten.",
                            },
                        },
                        "required": ["vraag"],
                    },
                },
                {
                    "name": "zet_visite_modus",
                    "description": (
                        "Zet de visite-modus (privéschild) aan of uit. Gebruik dit UITSLUITEND bij een expliciete verwijzing "
                        "naar visite, gasten, bezoek of privéschild (nooit bij 'dat hoeft niet')."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "actief": {"type": "BOOLEAN"}
                        },
                        "required": ["actief"],
                    },
                },
            ]
        }
    ]


def _terminate_process_tree(proc: subprocess.Popen[Any] | None, *, timeout_s: float = 1.8) -> None:
    """Terminate a spawned `codex app-server` and its entire POSIX process group so zero orphans remain."""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            if os.name != "nt":
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except OSError:
                    proc.terminate()
            else:
                proc.terminate()
            try:
                proc.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                if os.name != "nt":
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except OSError:
                        proc.kill()
                else:
                    proc.kill()
    except Exception:
        pass


@dataclass(frozen=True)
class CodexVoiceCall:
    """Host-proven transport identity for just one live call; not owner authority."""

    session_id: str
    _check_live: Callable[[], None] = field(repr=False)

    def check_live(self) -> None:
        self._check_live()


_CURRENT_CODEX_VOICE_CALL: ContextVar[CodexVoiceCall | None] = ContextVar(
    "eva_current_codex_voice_call", default=None,
)


def current_codex_voice_call() -> CodexVoiceCall | None:
    """Internal handoff only; pairing, speech or this context cannot verify an owner."""
    return _CURRENT_CODEX_VOICE_CALL.get()


class _VoiceBridgeLease:
    """A worker's single-use binding; a warm worker has no active delegation rights."""

    def __init__(self, bridge: _LoopbackEvaVoiceBridge) -> None:
        self.secret = secrets.token_urlsafe(32)
        self._bridge = bridge
        self._lock = threading.Lock()
        self._live: CodexVoiceCall | None = None
        self._revoked = False

    def activate(
        self, session_id: str, *, is_worker_alive: Callable[[], bool], lifetime_seconds: float,
    ) -> None:
        if not session_id or lifetime_seconds <= 0:
            raise ValueError("Invalid Codex voice lease")
        deadline = time.monotonic() + lifetime_seconds

        def check_live() -> None:
            with self._lock:
                if self._revoked or time.monotonic() >= deadline or not is_worker_alive():
                    raise RuntimeError("Codex voice call is no longer live")

        with self._lock:
            if self._revoked or self._live is not None or not is_worker_alive():
                raise RuntimeError("Codex voice worker cannot acquire another call")
            self._live = CodexVoiceCall(session_id, check_live)
            self._bridge._activate_worker(self)

    def current(self) -> CodexVoiceCall:
        with self._lock:
            live = self._live
        if live is None:
            raise RuntimeError("Codex voice worker has no live call")
        live.check_live()
        return live

    def revoke(self) -> None:
        with self._lock:
            self._revoked = True
        self._bridge._remove_worker(self)


class _CodexWebrtcProcessSession:
    """Manages an active `codex app-server` WebRTC realtime session bridged to browser SDP."""

    def __init__(
        self, *, session_id: str, proc: subprocess.Popen[str],
        temp_dir: tempfile.TemporaryDirectory[str], bridge_lease: _VoiceBridgeLease | None = None,
        client_id: str = "",
    ) -> None:
        self.bridge_lease = bridge_lease
        self.session_id = session_id
        self.proc = proc
        self.temp_dir = temp_dir
        self.client_id = client_id
        self.created_at = time.monotonic()

    def revoke_delegation(self) -> None:
        if self.bridge_lease is not None:
            self.bridge_lease.revoke()

    def close(self) -> None:
        self.revoke_delegation()
        _terminate_process_tree(self.proc, timeout_s=1.8)
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass


class _WarmCodexWorker:
    """Pre-initialized `codex app-server` process with live keepalive reader & open thread for `<1.3s` WebRTC SDP."""

    def __init__(
        self,
        *,
        proc: subprocess.Popen[str],
        temp_dir: tempfile.TemporaryDirectory[str],
        token_sha: str,
        token_loader: Callable[[], tuple[str, str]],
        bridge_lease: _VoiceBridgeLease | None = None,
    ) -> None:
        from queue import SimpleQueue

        self.proc = proc
        self.temp_dir = temp_dir
        self.token_sha = token_sha
        self._token_loader = token_loader
        self.bridge_lease = bridge_lease
        self._write_lock = threading.Lock()
        self.inbox: SimpleQueue[dict[str, Any] | None] = SimpleQueue()
        self.capturing_inbox = True
        self.thread_id = ""
        self.seq = 0
        self.created_at = time.monotonic()
        self._closed = False
        threading.Thread(
            target=self._reader_loop,
            daemon=True,
            name="eva-codex-rt-reader",
        ).start()

    def send_obj(self, obj: dict[str, Any]) -> None:
        with self._write_lock:
            if self.proc.stdin is None or self.proc.poll() is not None:
                raise RuntimeError("Codex realtime proces is gesloten")
            self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()

    def _reader_loop(self) -> None:
        try:
            assert self.proc.stdout is not None
            while not self._closed:
                raw_line = self.proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if "id" in msg and "method" in msg:
                    if msg["method"] == "account/chatgptAuthTokens/refresh":
                        f_tok, f_acc = self._token_loader()
                        try:
                            self.send_obj(
                                {
                                    "id": msg["id"],
                                    "result": {
                                        "accessToken": f_tok,
                                        "chatgptAccountId": f_acc,
                                    },
                                }
                            )
                        except Exception:
                            pass
                    else:
                        try:
                            self.send_obj(
                                {"id": msg["id"], "error": {"code": -32601, "message": "Disallowed"}}
                            )
                        except Exception:
                            pass
                    continue
                if self.capturing_inbox:
                    self.inbox.put(msg)
        except Exception:
            pass
        finally:
            if self.bridge_lease is not None:
                self.bridge_lease.revoke()
            self.inbox.put(None)

    def set_capturing(self, enabled: bool) -> None:
        from queue import Empty

        self.capturing_inbox = enabled
        if not enabled:
            while True:
                try:
                    self.inbox.get_nowait()
                except Empty:
                    break

    def wait_for_rpc_id(self, target_id: int, timeout_s: float = 10.0) -> dict[str, Any]:
        from queue import Empty

        deadline = time.monotonic() + timeout_s
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("Codex realtime aanvraag duurde te lang")
            try:
                msg = self.inbox.get(timeout=min(rem, 1.0))
            except Empty:
                if self.proc.poll() is not None:
                    raise RuntimeError("Codex realtime proces onverwacht gestopt")
                continue
            if msg is None:
                raise RuntimeError("Codex realtime proces onverwacht gestopt")
            if msg.get("id") == target_id:
                if "error" in msg:
                    err_msg = (msg["error"] or {}).get("message") or "Realtime fout"
                    raise RuntimeError(str(err_msg))
                return dict(msg.get("result") or {})

    def is_usable(self, expected_token_sha: str) -> bool:
        return (
            not self._closed
            and bool(self.thread_id)
            and self.proc.poll() is None
            and self.token_sha == expected_token_sha
            and (time.monotonic() - self.created_at) < 180.0
        )

    def close(self) -> None:
        self._closed = True
        self.capturing_inbox = False
        if self.bridge_lease is not None:
            self.bridge_lease.revoke()
        _terminate_process_tree(self.proc, timeout_s=1.5)
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass


class _LoopbackEvaVoiceBridge:
    """Tiny stdlib loopback Responses SSE endpoint so Codex `v3` WebRTC delegates directly to Eva's Core/FastPath."""

    def __init__(self, handler_fn: Callable[[str], str]) -> None:
        self._handler_fn = handler_fn
        self._leases: dict[bytes, _VoiceBridgeLease] = {}
        self._server: http.server.ThreadingHTTPServer | None = None
        self.base_url: str = ""
        self._lock = threading.Lock()

    def new_worker(self) -> _VoiceBridgeLease:
        return _VoiceBridgeLease(self)

    def _activate_worker(self, lease: _VoiceBridgeLease) -> None:
        with self._lock:
            self._leases[sha256(lease.secret.encode("ascii")).digest()] = lease

    def _remove_worker(self, lease: _VoiceBridgeLease) -> None:
        key = sha256(lease.secret.encode("ascii")).digest()
        with self._lock:
            if self._leases.get(key) is lease:
                self._leases.pop(key)

    def _current_call(self, credential: str) -> CodexVoiceCall | None:
        if len(credential) != 43 or not credential.isascii():
            return None
        with self._lock:
            lease = self._leases.get(sha256(credential.encode("ascii")).digest())
        if lease is None:
            return None
        try:
            return lease.current()
        except RuntimeError:
            return None

    @staticmethod
    def _extract_delegation_text(body: Mapping[str, Any]) -> str:
        def _item_text(item: Mapping[str, Any]) -> str:
            c = item.get("content")
            if isinstance(c, str):
                return c.strip()
            if isinstance(c, list):
                parts = [
                    str(p.get("text") or p.get("transcript") or "").strip()
                    for p in c
                    if isinstance(p, Mapping) and str(p.get("text") or p.get("transcript") or "").strip()
                ]
                deleg_parts = [t for t in parts if t.startswith("<realtime_delegation>")]
                return deleg_parts[-1] if deleg_parts else (" ".join(parts).strip() if parts else "")
            return ""

        items = body.get("input")
        if not isinstance(items, list):
            return ""
        msg_items = [it for it in items if isinstance(it, Mapping) and it.get("role") in {"user", "assistant"}]
        users = [it for it in msg_items if it.get("role") == "user"]
        if not users:
            return ""
        raw = _item_text(users[-1])
        if raw.startswith("<realtime_delegation>"):
            try:
                root = ET.fromstring(raw)
                inner = (root.findtext("input") or "").strip()
                if inner:
                    raw = inner
            except ET.ParseError:
                pass
        # Preserve preceding spoken turns from this live voice call so requests like
        # "zet dit / een samenvatting op mijn Telegram" have full conversation context!
        prior_lines: list[str] = []
        last_user_idx = max(i for i, it in enumerate(msg_items) if it is users[-1])
        for it in msg_items[max(0, last_user_idx - 6) : last_user_idx]:
            txt = _item_text(it)
            if not txt or txt.startswith("<realtime_delegation>"):
                continue
            lbl = "Gebruiker" if it.get("role") == "user" else "Eva"
            prior_lines.append(f"{lbl}: {txt[:260]}")
        if prior_lines and raw:
            combined = f"{raw}\n[Eerder in dit lopende spraakgesprek: {' | '.join(prior_lines[-4:])}]"
            return combined[:4096]
        return raw[:4096]

    @staticmethod
    def _build_sse_created_chunk(req_id: str) -> bytes:
        init_ev = {
            "type": "response.created",
            "sequence_number": 0,
            "response": {
                "id": f"resp_{req_id}",
                "object": "response",
                "status": "in_progress",
                "output": [],
                "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            },
        }
        return f"event: response.created\ndata: {json.dumps(init_ev, ensure_ascii=False)}\n\n".encode("utf-8")

    @staticmethod
    def _build_sse_completion_chunks(reply_text: str, req_id: str, *, start_seq: int = 1) -> bytes:
        msg = {
            "id": f"msg_{req_id}",
            "type": "message",
            "role": "assistant",
            "phase": "final_answer",
            "status": "completed",
            "content": [{"type": "output_text", "text": reply_text, "annotations": []}],
        }
        resp_obj = {
            "id": f"resp_{req_id}",
            "object": "response",
            "status": "completed",
            "output": [msg],
            "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        }
        events = [
            {"type": "response.output_item.added", "output_index": 0, "item": {**msg, "status": "in_progress", "content": []}},
            {
                "type": "response.content_part.added",
                "item_id": msg["id"],
                "output_index": 0,
                "content_index": 0,
                "part": {"type": "output_text", "text": "", "annotations": []},
            },
            {
                "type": "response.output_text.delta",
                "item_id": msg["id"],
                "output_index": 0,
                "content_index": 0,
                "delta": reply_text,
            },
            {
                "type": "response.output_text.done",
                "item_id": msg["id"],
                "output_index": 0,
                "content_index": 0,
                "text": reply_text,
            },
            {"type": "response.output_item.done", "output_index": 0, "item": msg},
            {"type": "response.completed", "response": resp_obj},
        ]
        chunks: list[bytes] = []
        for offset, ev in enumerate(events):
            ev["sequence_number"] = start_seq + offset
            chunks.append(f"event: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))
        return b"".join(chunks)

    @classmethod
    def _build_sse_payload(cls, reply_text: str, req_id: str) -> bytes:
        return cls._build_sse_created_chunk(req_id) + cls._build_sse_completion_chunks(reply_text, req_id, start_seq=1)

    def ensure_started(self) -> str:
        with self._lock:
            if self._server is not None and self.base_url:
                return self.base_url
            bridge = self

            class _Handler(http.server.BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                    return

                def do_GET(self) -> None:  # noqa: N802
                    path_only = self.path.split("?", 1)[0]
                    if path_only == "/v1/models":
                        models_payload = json.dumps(
                            {
                                "object": "list",
                                "data": [{"id": "gpt-6.1-sol", "object": "model", "owned_by": "eva"}],
                            }
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(models_payload)))
                        self.end_headers()
                        self.wfile.write(models_payload)
                        return
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

                def do_POST(self) -> None:  # noqa: N802
                    if self.path.split("?", 1)[0] != "/v1/responses":
                        self.send_response(404)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    hdr_secret = self.headers.get("X-Eva-Voice-Bridge") or ""
                    call = bridge._current_call(hdr_secret)
                    if call is None:
                        self.send_response(401)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    try:
                        clen = min(2 * 1024 * 1024, max(0, int(self.headers.get("Content-Length") or "0")))
                        raw_body = self.rfile.read(clen) if clen else b"{}"
                        body = json.loads(raw_body.decode("utf-8", errors="replace"))
                        user_text = bridge._extract_delegation_text(body) if isinstance(body, dict) else ""
                    except Exception:
                        self.send_response(400)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    req_id = uuid4().hex[:16]
                    self.close_connection = True
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        self.wfile.write(bridge._build_sse_created_chunk(req_id))
                        self.wfile.flush()
                    except OSError:
                        return

                    if not user_text:
                        reply = "Sorry, ik verstond je net niet helemaal. Kun je dat nog eens zeggen?"
                    else:
                        out_box: list[str] = []
                        done_ev = threading.Event()

                        def _run_delegation() -> None:
                            token = _CURRENT_CODEX_VOICE_CALL.set(call)
                            try:
                                call.check_live()
                                text = bridge._handler_fn(user_text)
                                call.check_live()
                                out_box.append(str(text or "").strip() or "Ik heb nog geen resultaat.")
                            except Exception:
                                out_box.append(
                                    "Ik kan niet bevestigen wat er met de opdracht is gebeurd."
                                )
                            finally:
                                _CURRENT_CODEX_VOICE_CALL.reset(token)
                                done_ev.set()

                        threading.Thread(target=_run_delegation, daemon=True, name="eva-voice-deleg-work").start()
                        while not done_ev.wait(timeout=3.5):
                            try:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                            except OSError:
                                return
                        reply = out_box[0] if out_box else "Ik heb nog geen resultaat."

                    try:
                        self.wfile.write(bridge._build_sse_completion_chunks(reply, req_id, start_seq=1))
                        self.wfile.flush()
                    except OSError:
                        return

            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            srv.daemon_threads = True
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True, name="eva-codex-voice-bridge").start()
            self._server = srv
            self.base_url = f"http://127.0.0.1:{port}/v1"
            return self.base_url

    def config_toml_text(self, lease: _VoiceBridgeLease) -> str:
        url = self.ensure_started()
        return "\n".join(
            [
                'model_provider = "eva_voice"',
                'model = "gpt-6.1-sol"',
                'experimental_realtime_webrtc_call_base_url = "https://chatgpt.com/backend-api/codex"',
                'web_search = "disabled"',
                "",
                "[features]",
                "shell_tool = false",
                "apps = false",
                "plugins = false",
                "remote_plugin = false",
                "",
                "[model_providers.eva_voice]",
                'name = "EVA voice bridge"',
                f"base_url = {json.dumps(url)}",
                'wire_api = "responses"',
                "requires_openai_auth = true",
                "supports_websockets = false",
                "request_max_retries = 0",
                "stream_max_retries = 0",
                "",
                "[model_providers.eva_voice.http_headers]",
                f'"X-Eva-Voice-Bridge" = {json.dumps(lease.secret)}',
                "",
            ]
        )


class RealtimeVoiceHub:
    """Negotiates WebRTC (`gpt-realtime-2.1`, `gpt-realtime-2.1-mini`, Codex OAuth) & Gemini 3.8 Live WebSockets."""

    _STANDBY_POOL_TARGET = 0
    _ACTIVE_STANDBY_TARGET = 1
    _STANDBY_MAX_IDLE_SECONDS = 900.0
    _SESSION_MAX_AGE_SECONDS = 1200.0

    def __init__(
        self,
        runtime_root: Path,
        *,
        delegated_turn_handler: Callable[[str], str] | None = None,
    ) -> None:
        self.runtime_root = Path(runtime_root)
        self._lock = threading.Lock()
        self._codex_sessions: dict[str, _CodexWebrtcProcessSession] = {}
        self._standby_pool: list[_WarmCodexWorker] = []
        self._warming_count = 0
        self._reaper_running = False
        self._warm_cond = threading.Condition(self._lock)
        self._delegation_bridge = (
            _LoopbackEvaVoiceBridge(delegated_turn_handler) if delegated_turn_handler is not None else None
        )
        atexit.register(self.close_all)

    def _ensure_reaper_unlocked(self) -> None:
        if self._reaper_running:
            return
        self._reaper_running = True

        def _reap_loop() -> None:
            try:
                while True:
                    time.sleep(30.0)
                    to_close_sess: list[_CodexWebrtcProcessSession] = []
                    to_close_workers: list[_WarmCodexWorker] = []
                    now = time.monotonic()
                    with self._lock:
                        to_close_sess.extend(self._take_expired_unlocked(now))
                        kept_pool: list[_WarmCodexWorker] = []
                        for w in self._standby_pool:
                            if (
                                w._closed
                                or w.proc.poll() is not None
                                or (now - w.created_at) >= self._STANDBY_MAX_IDLE_SECONDS
                            ):
                                to_close_workers.append(w)
                            else:
                                kept_pool.append(w)
                        self._standby_pool = kept_pool
                        still_busy = bool(self._codex_sessions or self._standby_pool or self._warming_count > 0)
                        if not still_busy:
                            self._reaper_running = False
                    for s_obj in to_close_sess:
                        s_obj.close()
                    for w_obj in to_close_workers:
                        w_obj.close()
                    if not still_busy:
                        return
            except Exception:
                with self._lock:
                    self._reaper_running = False

        threading.Thread(target=_reap_loop, daemon=True, name="eva-codex-rt-reaper").start()

    def _take_expired_unlocked(self, now: float) -> list[_CodexWebrtcProcessSession]:
        expired = [
            sid
            for sid, sess in self._codex_sessions.items()
            if (now - sess.created_at) > self._SESSION_MAX_AGE_SECONDS or sess.proc.poll() is not None
        ]
        retired = [self._codex_sessions.pop(sid) for sid in expired]
        for session in retired:
            session.revoke_delegation()
        return retired

    @staticmethod
    def _clean_client_id(raw: Any) -> str:
        return re.sub(r"[^a-zA-Z0-9_.-]+", "", str(raw or "").strip())[:64]

    def _register_codex_session(
        self, session_id: str, worker: _WarmCodexWorker, *, client_id: str | None = None
    ) -> None:
        clean_cid = self._clean_client_id(client_id)
        retired: list[_CodexWebrtcProcessSession] = []
        try:
            with self._lock:
                retired.extend(self._take_expired_unlocked(time.monotonic()))
                # One active live voice session per logical screen/client: retire any older session
                # for the same client_id before admitting the replacement.
                if clean_cid:
                    same_client = [
                        sid for sid, sess in self._codex_sessions.items()
                        if sess.client_id == clean_cid
                    ]
                    for old_sid in same_client:
                        old = self._codex_sessions.pop(old_sid)
                        old.revoke_delegation()
                        retired.append(old)
                # Revoke under the lock before admitting the next session.
                while len(self._codex_sessions) >= 2:
                    oldest_sid = min(self._codex_sessions, key=lambda k: self._codex_sessions[k].created_at)
                    old = self._codex_sessions.pop(oldest_sid)
                    old.revoke_delegation()
                    retired.append(old)
                self._codex_sessions[session_id] = _CodexWebrtcProcessSession(
                    session_id=session_id, proc=worker.proc, temp_dir=worker.temp_dir,
                    bridge_lease=worker.bridge_lease, client_id=clean_cid,
                )
                if worker.bridge_lease is not None:
                    try:
                        process = worker.proc
                        worker.bridge_lease.activate(
                            session_id, is_worker_alive=lambda: process.poll() is None,
                            lifetime_seconds=self._SESSION_MAX_AGE_SECONDS,
                        )
                    except Exception:
                        self._codex_sessions.pop(session_id, None)
                        raise
                self._ensure_reaper_unlocked()
        finally:
            # Process exit can block; other calls must still be able to stop.
            for session in retired:
                session.close()

    def close_all(self) -> None:
        sessions_to_close: list[_CodexWebrtcProcessSession] = []
        workers_to_close: list[_WarmCodexWorker] = []
        with self._lock:
            sessions_to_close.extend(self._codex_sessions.values())
            for sess in sessions_to_close:
                sess.revoke_delegation()
            self._codex_sessions.clear()
            workers_to_close.extend(self._standby_pool)
            self._standby_pool.clear()
        for sess in sessions_to_close:
            sess.close()
        for w in workers_to_close:
            w.close()

    def stop_session(self, session_id: str | None = None) -> dict[str, Any]:
        sessions_to_close: list[_CodexWebrtcProcessSession] = []
        with self._lock:
            if session_id:
                sess = self._codex_sessions.pop(session_id, None)
                if sess is not None:
                    sessions_to_close.append(sess)
            else:
                sessions_to_close.extend(self._codex_sessions.values())
                self._codex_sessions.clear()
            for sess in sessions_to_close:
                sess.revoke_delegation()
        for sess in sessions_to_close:
            sess.close()
        return {"ok": True}

    @staticmethod
    def _read_codex_tokens(primary_path: Path, fallback_path: Path | None = None) -> tuple[str, str]:
        """Extract (access_token, account_id) from either a flat lease file or nested ~/.codex/auth.json."""
        for candidate in (primary_path, fallback_path):
            if candidate is None or not candidate.is_file():
                continue
            try:
                raw = json.loads(candidate.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    continue
                tok_obj = raw.get("tokens") if isinstance(raw.get("tokens"), dict) else raw
                acc_tok = str(tok_obj.get("access_token") or raw.get("access_token") or "").strip()
                acc_id = str(tok_obj.get("account_id") or raw.get("account_id") or "").strip()
                if acc_tok and acc_id:
                    return acc_tok, acc_id
            except Exception:
                continue
        return "", ""

    def _spawn_warm_codex_worker(
        self,
        *,
        codex_lease_path: Path,
        codex_fallback_auth_path: Path | None = None,
    ) -> _WarmCodexWorker:
        codex_bin = shutil.which("codex") or "/usr/local/bin/codex"
        if not Path(codex_bin).is_file():
            raise RuntimeError("Codex CLI is niet geïnstalleerd voor ChatGPT Live WebRTC")
        access_token, account_id = self._read_codex_tokens(codex_lease_path, codex_fallback_auth_path)
        if not access_token or not account_id:
            raise RuntimeError("ChatGPT/Codex sessie is verlopen; koppel opnieuw in Stap 1.")
        import hashlib

        token_sha = hashlib.sha256(f"{account_id}:{access_token}".encode("utf-8")).hexdigest()[:24]
        temp_dir = tempfile.TemporaryDirectory(prefix="eva-rt-webrtc-", ignore_cleanup_errors=True)
        # Write lean config.toml disabling extraneous MCP apps/plugins (~1s faster boot)
        # and wiring loopback Eva delegation bridge when attached.
        cfg_path = Path(temp_dir.name) / "config.toml"
        bridge = self._delegation_bridge
        bridge_lease = None if bridge is None else bridge.new_worker()
        if bridge is not None and bridge_lease is not None:
            cfg_path.write_text(bridge.config_toml_text(bridge_lease), encoding="utf-8")
        else:
            cfg_path.write_text(
                "\n".join(
                    [
                        'experimental_realtime_webrtc_call_base_url = "https://chatgpt.com/backend-api/codex"',
                        'web_search = "disabled"',
                        "",
                        "[features]",
                        "shell_tool = false",
                        "apps = false",
                        "plugins = false",
                        "remote_plugin = false",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
        try:
            cfg_path.chmod(0o600)
        except OSError:
            pass

        proc = subprocess.Popen(  # noqa: S603 - pinned local codex binary with isolated CODEX_HOME
            [codex_bin, "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            cwd=temp_dir.name,
            start_new_session=(os.name != "nt"),
            env={
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "HOME": temp_dir.name,
                "CODEX_HOME": temp_dir.name,
            },
        )
        worker = _WarmCodexWorker(
            proc=proc,
            temp_dir=temp_dir,
            bridge_lease=bridge_lease,
            token_sha=token_sha,
            token_loader=lambda: (
                self._read_codex_tokens(codex_lease_path, codex_fallback_auth_path)[0] or access_token,
                self._read_codex_tokens(codex_lease_path, codex_fallback_auth_path)[1] or account_id,
            ),
        )
        try:
            worker.seq += 1
            worker.send_obj(
                {
                    "id": worker.seq,
                    "method": "initialize",
                    "params": {
                        "clientInfo": {"name": "eva_stage_realtime", "version": "1.0.0"},
                        "capabilities": {"experimentalApi": True},
                    },
                }
            )
            worker.wait_for_rpc_id(worker.seq, timeout_s=20.0)
            worker.send_obj({"method": "initialized"})

            worker.seq += 1
            worker.send_obj(
                {
                    "id": worker.seq,
                    "method": "account/login/start",
                    "params": {
                        "type": "chatgptAuthTokens",
                        "accessToken": access_token,
                        "chatgptAccountId": account_id,
                    },
                }
            )
            worker.wait_for_rpc_id(worker.seq, timeout_s=20.0)

            thread_params: dict[str, Any] = {
                "ephemeral": True,
                "cwd": temp_dir.name,
                "approvalPolicy": "never",
                "sandbox": "read-only",
                "environments": [],
                "dynamicTools": [],
            }
            if self._delegation_bridge is not None:
                thread_params["model"] = "gpt-6.1-sol"
                thread_params["modelProvider"] = "eva_voice"
                thread_params["baseInstructions"] = (
                    "Eva voert alle redenering en acties uit via de lokale Nederlandse provider. Gebruik geen ingebouwde tools."
                )

            worker.seq += 1
            worker.send_obj(
                {
                    "id": worker.seq,
                    "method": "thread/start",
                    "params": thread_params,
                }
            )
            th_res = worker.wait_for_rpc_id(worker.seq, timeout_s=20.0)
            thread_id = str((th_res.get("thread") or {}).get("id") or "")
            if not thread_id:
                raise RuntimeError("Kon geen realtime spraaksessie-thread openen")
            worker.thread_id = thread_id
            # Drain notifications while parked in standby (auth refresh stays live!)
            worker.set_capturing(False)
            return worker
        except Exception:
            worker.close()
            raise

    def warm_standby_async(
        self,
        codex_lease_path: Path,
        codex_fallback_auth_path: Path | None = None,
        *,
        target_count: int | None = None,
    ) -> None:
        """Warm at most `target_count` on-demand `codex app-server` workers (0 at cold boot; 1 during active voice, auto-reaped after 180s)."""
        goal = max(0, min(2, int(target_count if target_count is not None else self._STANDBY_POOL_TARGET)))
        if goal <= 0:
            return
        acc_tok, acc_id = self._read_codex_tokens(codex_lease_path, codex_fallback_auth_path)
        if not acc_tok or not acc_id:
            return
        import hashlib

        tok_sha = hashlib.sha256(f"{acc_id}:{acc_tok}".encode("utf-8")).hexdigest()[:24]
        stale_to_close: list[_WarmCodexWorker] = []
        to_spawn = 0
        with self._lock:
            usable: list[_WarmCodexWorker] = []
            for w in self._standby_pool:
                if w.is_usable(tok_sha):
                    usable.append(w)
                else:
                    stale_to_close.append(w)
            self._standby_pool = usable
            deficit = goal - (len(self._standby_pool) + self._warming_count)
            if deficit > 0:
                to_spawn = deficit
                self._warming_count += to_spawn
                self._ensure_reaper_unlocked()
        for sw in stale_to_close:
            sw.close()

        for slot_idx in range(to_spawn):
            def _bg() -> None:
                new_worker: _WarmCodexWorker | None = None
                try:
                    new_worker = self._spawn_warm_codex_worker(
                        codex_lease_path=codex_lease_path,
                        codex_fallback_auth_path=codex_fallback_auth_path,
                    )
                    overflow: _WarmCodexWorker | None = None
                    with self._lock:
                        if len(self._standby_pool) < goal:
                            self._standby_pool.append(new_worker)
                            self._ensure_reaper_unlocked()
                            new_worker = None
                        else:
                            overflow = new_worker
                            new_worker = None
                    if overflow is not None:
                        overflow.close()
                except Exception:
                    if new_worker is not None:
                        new_worker.close()
                finally:
                    with self._warm_cond:
                        self._warming_count = max(0, self._warming_count - 1)
                        self._warm_cond.notify_all()

            threading.Thread(
                target=_bg,
                daemon=True,
                name=f"eva-rt-standby-warm-{slot_idx}",
            ).start()

    def negotiate_openai_or_codex_webrtc(
        self,
        *,
        offer_sdp: str,
        model: str,
        voice: str,
        stage_snapshot: Mapping[str, Any],
        openai_api_key: str | None,
        codex_lease_path: Path,
        codex_fallback_auth_path: Path | None = None,
        noise_reduction: str | None = None,
        client_id: str | None = None,
    ) -> dict[str, Any]:
        """Exchange browser WebRTC SDP offer for remote SDP answer using OpenAI Realtime API or ChatGPT/Codex OAuth."""
        if not offer_sdp or not offer_sdp.lstrip().startswith("v=0") or len(offer_sdp) > 131_072:
            raise ValueError("Ongeldig WebRTC SDP-aanbod vanuit de browser")

        target_model = model if model in {"gpt-realtime-2.1", "gpt-realtime-2.1-mini"} else "gpt-realtime-2.1"
        allowed_all_voices = CODEX_V3_SUPPORTED_VOICES | {"marin", "cedar", "coral", "sage", "alloy", "shimmer"}
        safe_voice = voice if voice in allowed_all_voices else "juniper"
        instructions = build_realtime_eva_instructions(stage_snapshot)
        tools = [] if guest_session(stage_snapshot) else build_openai_realtime_tools()
        # Browser getUserMedia already applies WebRTC hardware AEC + NS + AGC; stacking server-side
        # far_field NR on top clips soft laptop speech so utterances get dropped!
        nr_cfg = (
            {"type": noise_reduction}
            if noise_reduction in {"far_field", "near_field"}
            else None
        )
        fast_vad = {
            "type": "server_vad",
            "threshold": 0.46,
            "prefix_padding_ms": 450,
            "silence_duration_ms": 620,
            "create_response": True,
            "interrupt_response": True,
        }

        lang_short = _snapshot_language(stage_snapshot).short_code
        # OpenAI Realtime GA schema (used by Codex `v3` WebRTC)
        session_update_ga = {
            "type": "session.update",
            "session": {
                "type": "realtime",
                "instructions": instructions,
                "audio": {
                    "input": {
                        "noise_reduction": nr_cfg,
                        "transcription": {"model": "gpt-4o-mini-transcribe", "language": lang_short},
                        "turn_detection": fast_vad,
                    }
                },
                "tools": tools,
                "tool_choice": "auto",
            },
        }
        # OpenAI Realtime Beta schema (used by `/v1/realtime` with `OpenAI-Beta: realtime=v1`)
        session_update_beta = {
            "type": "session.update",
            "session": {
                "instructions": instructions,
                "voice": safe_voice,
                "input_audio_noise_reduction": nr_cfg,
                "input_audio_transcription": {"model": "gpt-4o-mini-transcribe", "language": lang_short},
                "turn_detection": fast_vad,
                "tools": tools,
                "tool_choice": "auto",
            },
        }
        session_update_fallback = {
            "type": "session.update",
            "session": {
                "type": "realtime",
                "instructions": instructions,
                "tools": tools,
                "tool_choice": "auto",
            },
        }

        # 1. Direct OpenAI Realtime WebRTC when an OpenAI Platform API key is stored in Eva's Vault/Settings
        clean_key = (openai_api_key or "").strip()
        if clean_key and clean_key != "eva-local-keyless-endpoint":
            answer_sdp, resolved_model = self._negotiate_direct_openai_webrtc(
                offer_sdp=offer_sdp,
                api_key=clean_key,
                requested_model=target_model,
                voice=safe_voice,
                instructions=instructions,
            )
            return {
                "ok": True,
                "session_id": f"rt_oai_{uuid4().hex[:16]}",
                "transport": "webrtc",
                "protocol": "openai_realtime",
                "backend": "openai_realtime_api",
                "model": resolved_model,
                "voice": safe_voice,
                "answer_sdp": answer_sdp,
                "session_update": session_update_beta,
                "session_update_ga": session_update_ga,
                "session_update_beta": session_update_beta,
                "session_update_fallback": session_update_fallback,
            }

        # 2. Zero-extra-key ChatGPT / Codex OAuth WebRTC (`codex app-server` `thread/realtime/start` v3)
        acc_tok, acc_id = self._read_codex_tokens(codex_lease_path, codex_fallback_auth_path)
        if acc_tok and acc_id:
            v3_instructions = build_codex_v3_eva_instructions(stage_snapshot)
            v3_voice = normalize_codex_v3_voice(safe_voice)
            v3_initial_items = build_codex_v3_dutch_initial_items(stage_snapshot)
            return self._negotiate_codex_oauth_webrtc(
                offer_sdp=offer_sdp,
                requested_model=target_model,
                voice=v3_voice,
                instructions=v3_instructions,
                initial_items=v3_initial_items,
                session_update_payload=None,
                codex_lease_path=codex_lease_path,
                codex_fallback_auth_path=codex_fallback_auth_path,
                client_id=client_id,
            )

        raise RuntimeError(
            "Log eerst in met je ChatGPT-account (Stap 1) of zet een OpenAI API-sleutel in Eva's Kluis voor GPT Realtime 2.1."
        )

    @staticmethod
    def _negotiate_direct_openai_webrtc(
        *,
        offer_sdp: str,
        api_key: str,
        requested_model: str,
        voice: str,
        instructions: str,
    ) -> tuple[str, str]:
        # Try requested model first (e.g. gpt-realtime-2.1), with automatic fallback to gpt-realtime / gpt-4o-realtime-preview
        candidates = [requested_model]
        if requested_model == "gpt-realtime-2.1":
            candidates.extend(["gpt-realtime", "gpt-4o-realtime-preview"])
        elif requested_model == "gpt-realtime-2.1-mini":
            candidates.extend(["gpt-realtime-mini", "gpt-4o-mini-realtime-preview"])

        last_err = "OpenAI Realtime API weigerde de verbinding"
        for cand_model in candidates:
            conn = http.client.HTTPSConnection("api.openai.com", timeout=15.0, context=ssl.create_default_context())
            try:
                path = f"/v1/realtime?model={quote(cand_model)}&voice={quote(voice)}"
                conn.request(
                    "POST",
                    path,
                    body=offer_sdp.encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/sdp",
                        "OpenAI-Beta": "realtime=v1",
                    },
                )
                resp = conn.getresponse()
                raw = resp.read(262_144).decode("utf-8", errors="replace")
                if resp.status in (200, 201) and "v=0" in raw:
                    _ = instructions
                    return raw, cand_model
                last_err = f"OpenAI Realtime ({cand_model}) gaf HTTP {resp.status}"
            except OSError as exc:
                last_err = f"Netwerkfout naar OpenAI Realtime: {exc}"
            finally:
                conn.close()
        raise RuntimeError(last_err)

    def _negotiate_codex_oauth_webrtc(
        self,
        *,
        offer_sdp: str,
        requested_model: str,
        voice: str,
        instructions: str,
        initial_items: list[dict[str, str]] | None = None,
        session_update_payload: dict[str, Any] | None,
        codex_lease_path: Path,
        codex_fallback_auth_path: Path | None = None,
        client_id: str | None = None,
    ) -> dict[str, Any]:
        access_token, account_id = self._read_codex_tokens(codex_lease_path, codex_fallback_auth_path)
        if not access_token or not account_id:
            raise RuntimeError("ChatGPT/Codex sessie is verlopen; koppel opnieuw in Stap 1.")
        import hashlib

        tok_sha = hashlib.sha256(f"{account_id}:{access_token}".encode("utf-8")).hexdigest()[:24]

        t_start = time.monotonic()
        # Claim a pre-warmed standby worker immediately (~0.0s boot!), or wait briefly if one is already mid-boot
        worker: _WarmCodexWorker | None = None
        stale_workers: list[_WarmCodexWorker] = []
        with self._warm_cond:
            wait_deadline = time.monotonic() + 7.5
            while True:
                while self._standby_pool:
                    cand = self._standby_pool.pop(0)
                    if cand.is_usable(tok_sha):
                        worker = cand
                        break
                    stale_workers.append(cand)
                if worker is not None or self._warming_count <= 0:
                    break
                rem = wait_deadline - time.monotonic()
                if rem <= 0:
                    break
                self._warm_cond.wait(timeout=rem)
        for sw in stale_workers:
            sw.close()

        warm_hit = worker is not None
        if worker is None:
            worker = self._spawn_warm_codex_worker(
                codex_lease_path=codex_lease_path,
                codex_fallback_auth_path=codex_fallback_auth_path,
            )

        from queue import Empty

        thread_id = worker.thread_id
        worker.set_capturing(True)
        v3_voice = normalize_codex_v3_voice(voice)
        use_loopback_delegation = worker.bridge_lease is not None
        session_id = f"rt_cdx_{secrets.token_hex(16)}"

        try:
            # Try requested model (gpt-realtime-2.1 / gpt-realtime-2.1-mini) first, then ChatGPT's gpt-live-1-codex alias
            model_candidates = [requested_model]
            if "gpt-live-1-codex" not in model_candidates:
                model_candidates.append("gpt-live-1-codex")

            answer_sdp = ""
            resolved_model = requested_model
            for cand_model in model_candidates:
                worker.seq += 1
                rt_start_params: dict[str, Any] = {
                    "threadId": thread_id,
                    "outputModality": "audio",
                    "version": "v3",
                    "transport": {"type": "webrtc", "sdp": offer_sdp},
                    "clientManagedHandoffs": not use_loopback_delegation,
                    "delegationAckFiller": False,
                    "codexResponseHandoffMode": "commentary",
                    "model": cand_model,
                    "voice": v3_voice,
                    "includeStartupContext": False,
                    "prompt": instructions,
                }
                if initial_items:
                    rt_start_params["initialItems"] = initial_items
                worker.send_obj(
                    {
                        "id": worker.seq,
                        "method": "thread/realtime/start",
                        "params": rt_start_params,
                    }
                )
                try:
                    worker.wait_for_rpc_id(worker.seq, timeout_s=8.0)
                except RuntimeError:
                    continue

                deadline = time.monotonic() + 10.0
                got_error = False
                while time.monotonic() < deadline:
                    rem = max(0.05, min(1.0, deadline - time.monotonic()))
                    try:
                        ev = worker.inbox.get(timeout=rem)
                    except Empty:
                        if worker.proc.poll() is not None:
                            got_error = True
                            break
                        continue
                    if ev is None:
                        got_error = True
                        break
                    method = ev.get("method")
                    params = ev.get("params") or {}
                    if params.get("threadId") != thread_id:
                        continue
                    if method in {"thread/realtime/error", "thread/realtime/closed"}:
                        got_error = True
                        break
                    if method == "thread/realtime/sdp" and isinstance(params.get("sdp"), str):
                        answer_sdp = params["sdp"]
                        resolved_model = cand_model
                        break
                if answer_sdp and not got_error:
                    break

            if not answer_sdp:
                raise RuntimeError(
                    "ChatGPT Live WebRTC gaf geen SDP-antwoord. Zet eventueel in Koppelingen & Kluis een directe OpenAI of Gemini Live sleutel."
                )

            # Switch back to drain-only mode (worker's _reader_loop keeps answering auth refresh during the call!)
            worker.set_capturing(False)

            self._register_codex_session(session_id, worker, client_id=client_id)

            # Replenish at most 1 warm standby worker AFTER SDP answer is ready (avoids CPU contention during handshake)
            self.warm_standby_async(
                codex_lease_path,
                codex_fallback_auth_path,
                target_count=self._ACTIVE_STANDBY_TARGET,
            )

            elapsed_ms = int((time.monotonic() - t_start) * 1000)
            print(
                f"Eva realtime codex_v3 started model={resolved_model} voice={v3_voice} "
                f"warm_hit={warm_hit} elapsed_ms={elapsed_ms} "
                f"instr_len={len(instructions)} initial_items={len(initial_items or ())}",
                flush=True,
            )
            return {
                "ok": True,
                "session_id": session_id,
                "transport": "webrtc",
                "protocol": "codex_v3",
                "backend": "chatgpt_codex_webrtc",
                "model": resolved_model,
                "requested_model": requested_model,
                "voice": v3_voice,
                "answer_sdp": answer_sdp,
                "session_update": session_update_payload,
            }
        except Exception:
            worker.close()
            raise


async def run_gemini_live_bridge(
    *,
    browser_ws: Any,
    gemini_api_key: str,
    requested_model: str,
    voice: str,
    stage_snapshot: Mapping[str, Any],
    execute_core_turn: Callable[[str], dict[str, Any]],
    set_guest_mode_fn: Callable[[bool], dict[str, Any]],
    execute_vision_look: Callable[[str, str], dict[str, Any]] | None = None,
    execute_fast_tool: Callable[[str, Mapping[str, Any]], dict[str, Any]] | None = None,
) -> None:
    """Full-duplex WebSocket bridge between browser 16kHz/24kHz PCM and Google Gemini 3.8 Live (`BidiGenerateContent`)."""
    from eva.adapters.connectors.appliance_gemini_live_ws import connect_gemini_live_websocket

    clean_key = (gemini_api_key or "").strip()
    if not clean_key:
        await browser_ws.send_json(
            {
                "type": "error",
                "need_key": "gemini_live",
                "detail": (
                    "Plak eenmalig je Google Gemini API-sleutel in Eva's AES-256 Kluis om "
                    "Gemini 3.8 Live (native spraak) te activeren."
                ),
            }
        )
        return

    safe_voice = voice if voice in {"Aoede", "Kore", "Leda", "Puck", "Charon", "Fenrir"} else "Aoede"
    instructions = build_realtime_eva_instructions(stage_snapshot)
    tools = [] if guest_session(stage_snapshot) else build_gemini_live_tools()

    model_candidates = [
        f"models/{requested_model}" if not requested_model.startswith("models/") else requested_model,
        "models/gemini-2.5-flash-native-audio-preview-12-2025",
        "models/gemini-2.0-flash-live-001",
    ]
    seen_models: list[str] = []
    for m in model_candidates:
        if m not in seen_models:
            seen_models.append(m)

    uri_v1alpha = (
        "wss://generativelanguage.googleapis.com/ws/"
        f"google.ai.generativelanguage.v1alpha.GenerativeService.BidiGenerateContent?key={quote(clean_key)}"
    )
    uri_v1beta = (
        "wss://generativelanguage.googleapis.com/ws/"
        f"google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent?key={quote(clean_key)}"
    )

    upstream = None
    active_model = seen_models[0]
    for cand_model in seen_models:
        # Try v1alpha with Native Affective Dialog (emotional prosody matching) & Proactive Audio
        # (ignoring background room talk not addressed to Eva) first, with automatic clean v1beta fallback.
        attempts: list[tuple[str, bool]] = [(uri_v1alpha, True), (uri_v1beta, False)]
        for target_uri, enable_affective_proactive in attempts:
            ws = None
            try:
                ws = await connect_gemini_live_websocket(target_uri, open_timeout=10.0)
                gen_cfg: dict[str, Any] = {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {
                        "voiceConfig": {
                            "prebuiltVoiceConfig": {"voiceName": safe_voice}
                        }
                    },
                }
                setup_body: dict[str, Any] = {
                    "model": cand_model,
                    "generationConfig": gen_cfg,
                    "systemInstruction": {
                        "parts": [{"text": instructions}]
                    },
                    "tools": tools,
                }
                if enable_affective_proactive:
                    gen_cfg["enableAffectiveDialog"] = True
                    setup_body["proactiveAudio"] = {"proactiveAudio": True}
                await ws.send(json.dumps({"setup": setup_body}, ensure_ascii=False))
                first_raw = await asyncio.wait_for(ws.recv(), timeout=8.0)
                first_msg = json.loads(first_raw.decode("utf-8") if isinstance(first_raw, bytes) else first_raw)
                if "setupComplete" in first_msg:
                    upstream = ws
                    active_model = cand_model
                    break
                await ws.close()
            except Exception:
                if ws is not None:
                    try:
                        await ws.close()
                    except Exception:
                        pass
                upstream = None
        if upstream is not None:
            break

    if upstream is None:
        await browser_ws.send_json(
            {
                "type": "error",
                "detail": "Kon geen Gemini Live sessie openen. Controleer je Gemini API-sleutel in Eva's Kluis.",
            }
        )
        return

    await browser_ws.send_json(
        {
            "type": "ready",
            "model": active_model.replace("models/", ""),
            "voice": safe_voice,
            "sample_rate_in": 16000,
            "sample_rate_out": 24000,
        }
    )

    stop_event = asyncio.Event()

    async def _browser_to_gemini() -> None:
        try:
            while not stop_event.is_set():
                msg = await browser_ws.receive_json()
                mtype = msg.get("type")
                if mtype == "audio" and isinstance(msg.get("pcm16_b64"), str):
                    await upstream.send(
                        json.dumps(
                            {
                                "realtimeInput": {
                                    "mediaChunks": [
                                        {
                                            "mimeType": "audio/pcm;rate=16000",
                                            "data": msg["pcm16_b64"],
                                        }
                                    ]
                                }
                            }
                        )
                    )
                elif mtype == "text" and isinstance(msg.get("text"), str) and msg["text"].strip():
                    await upstream.send(
                        json.dumps(
                            {
                                "clientContent": {
                                    "turns": [
                                        {
                                            "role": "user",
                                            "parts": [{"text": msg["text"].strip()[:2000]}],
                                        }
                                    ],
                                    "turnComplete": True,
                                }
                            },
                            ensure_ascii=False,
                        )
                    )
                elif mtype == "stop":
                    stop_event.set()
                    return
        except Exception:
            stop_event.set()

    async def _gemini_to_browser() -> None:
        try:
            async for raw in upstream:
                if stop_event.is_set():
                    return
                ev = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
                sc = ev.get("serverContent")
                if isinstance(sc, dict):
                    if sc.get("interrupted"):
                        await browser_ws.send_json({"type": "interrupted"})
                    model_turn = sc.get("modelTurn")
                    if isinstance(model_turn, dict):
                        for part in model_turn.get("parts") or []:
                            if not isinstance(part, dict):
                                continue
                            inline = part.get("inlineData")
                            if isinstance(inline, dict) and inline.get("data"):
                                await browser_ws.send_json(
                                    {
                                        "type": "audio",
                                        "pcm24_b64": inline["data"],
                                    }
                                )
                            if isinstance(part.get("text"), str) and part["text"].strip():
                                await browser_ws.send_json(
                                    {"type": "transcript", "role": "eva", "text": part["text"]}
                                )
                    if sc.get("turnComplete"):
                        await browser_ws.send_json({"type": "turn_complete"})

                tool_call = ev.get("toolCall")
                if tools and isinstance(tool_call, dict):
                    fn_responses = []
                    for fc in tool_call.get("functionCalls") or []:
                        if not isinstance(fc, dict):
                            continue
                        fn_id = str(fc.get("id") or "")
                        fn_name = str(fc.get("name") or "")
                        args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                        await browser_ws.send_json({"type": "tool_start", "name": fn_name})
                        if fn_name == "open_scherm_paneel":
                            panel = str(args.get("paneel") or "integrations")
                            await browser_ws.send_json({"type": "conjure_panel", "panel": panel})
                            result_obj = {"ok": True, "geopend_paneel": panel}
                        elif fn_name == "zet_visite_modus":
                            gm_res = await asyncio.to_thread(set_guest_mode_fn, bool(args.get("actief", True)))
                            await browser_ws.send_json({"type": "stage_update", "stage": gm_res.get("stage")})
                            result_obj = {"ok": True, "visite_modus": bool(args.get("actief", True))}
                        elif fn_name in {"snel_huis_lezen_of_bedienen", "gebruik_eigen_vaardigheid_of_kluis"} and execute_fast_tool is not None:
                            result_obj = await asyncio.to_thread(execute_fast_tool, fn_name, args)
                        elif fn_name == "bekijk_camera_beeld" and execute_vision_look is not None:
                            vis_out = await asyncio.to_thread(
                                execute_vision_look,
                                str(args.get("camera_hint") or ""),
                                str(args.get("vraag") or "Beschrijf wat je op het beeld ziet."),
                            )
                            result_obj = {
                                "camera": str(vis_out.get("camera_label") or "camera"),
                                "waarneming_nl": str(vis_out.get("summary_nl") or ""),
                            }
                        else:
                            verzoek = str(args.get("verzoek") or "").strip() or "Kijk even in huis"
                            turn_out = await asyncio.to_thread(execute_core_turn, verzoek)
                            await browser_ws.send_json(
                                {
                                    "type": "stage_update",
                                    "stage": turn_out.get("stage"),
                                    "applied_changes": turn_out.get("applied_changes") or [],
                                    "conjure_panel": turn_out.get("conjure_panel"),
                                    "conjure_preset": turn_out.get("conjure_preset"),
                                }
                            )
                            result_obj = {"antwoord_uit_eva_kern": str(turn_out.get("reply_text") or "")}
                        fn_responses.append(
                            {"id": fn_id, "name": fn_name, "response": {"result": result_obj}}
                        )
                    if fn_responses:
                        await upstream.send(
                            json.dumps({"toolResponse": {"functionResponses": fn_responses}}, ensure_ascii=False)
                        )
        except Exception:
            stop_event.set()

    try:
        t1 = asyncio.create_task(_browser_to_gemini())
        t2 = asyncio.create_task(_gemini_to_browser())
        await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
        stop_event.set()
        for t in (t1, t2):
            t.cancel()
        await asyncio.gather(t1, t2, return_exceptions=True)
    finally:
        try:
            await upstream.close()
        except Exception:
            pass


__all__ = [
    "REALTIME_MODEL_CATALOG",
    "RealtimeVoiceHub",
    "VALID_REALTIME_MODELS",
    "build_gemini_live_tools",
    "build_openai_realtime_tools",
    "build_realtime_eva_instructions",
    "clean_spoken_dutch",
    "pick_dutch_filler_phrase",
    "run_gemini_live_bridge",
    "synthesize_neural_dutch_mp3",
]

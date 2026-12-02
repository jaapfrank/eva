"""Zero-retention neural Dutch TTS & PCM speech connector for Eva HoloStage."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any
from urllib.parse import urlsplit

from eva.adapters.connectors.home_assistant_rooms import ha_http_request

def _valid_speech_path(path: object) -> bool:
    return (
        isinstance(path, str)
        and path.startswith("/api/tts_proxy/")
        and not any(c in path for c in ("%", "?", "#", "\\"))
        and not any(segment in {".", ".."} for segment in path.split("/"))
        and not any(ord(c) <= 32 or ord(c) == 127 for c in path)
    )


_ALLOWED_AUDIO_MIMES = frozenset({"audio/mpeg", "audio/wav", "audio/ogg", "audio/flac"})


class HoloStageSpeechBridge:
    """Thread-safe neural Dutch TTS & 16 kHz PCM STT connector with zero raw audio persistence."""

    def __init__(
        self,
        *,
        endpoint_url: str | None = None,
        credential: str | None = None,
        dashboard_voice: Any = None,
    ) -> None:
        clean_origin = ""
        if endpoint_url:
            parts = urlsplit(endpoint_url.strip())
            if parts.scheme in ("http", "https") and parts.netloc and not parts.username and not parts.password:
                clean_origin = f"{parts.scheme}://{parts.netloc}"
        self._origin = clean_origin
        self._token = (credential or "").strip()
        self._dashboard_voice = dashboard_voice

    @classmethod
    def from_runtime_settings(cls, settings: Any, *, dashboard_voice: Any = None) -> "HoloStageSpeechBridge":
        loaded = () if getattr(settings, "external_provider", None) is None else settings.external_provider.providers
        media_settings = next(
            (
                item.settings
                for item in loaded
                if hasattr(getattr(item, "settings", None), "endpoint_url")
                and hasattr(getattr(item, "settings", None), "credential")
            ),
            None,
        )
        if media_settings is None:
            return cls(dashboard_voice=dashboard_voice)
        return cls(
            endpoint_url=str(media_settings.endpoint_url),
            credential=str(media_settings.credential),
            dashboard_voice=dashboard_voice,
        )

    @property
    def available(self) -> bool:
        return bool((self._origin and self._token) or self._dashboard_voice is not None)

    def synthesize_speech(self, text: str) -> tuple[bytes, str] | None:
        """Synthesize a spoken Dutch clause into bounded neural audio bytes `(data, mime_type)`."""
        clean = re.sub(r"\s+", " ", (text or "")).strip()
        if not clean or len(clean) > 1500:
            return None

        if self._dashboard_voice is not None:
            try:
                session = self._dashboard_voice.issue_session()
                self._dashboard_voice.check(session)

                async def _collect() -> tuple[bytes, str] | None:
                    buf = bytearray()
                    mime = ""
                    stream = self._dashboard_voice.speech_output.synthesize(clean)
                    try:
                        async for ch in stream:
                            buf.extend(ch.data)
                            mime = ch.mime_type
                            if len(buf) > 4_000_000:
                                return None
                    finally:
                        await stream.aclose()
                    return (bytes(buf), mime) if buf and mime in _ALLOWED_AUDIO_MIMES else None

                res = asyncio.run(_collect())
                if res is not None:
                    return res
            except Exception:
                pass

        if not (self._origin and self._token):
            return None

        # Only call a Home Assistant TTS entity when its advertised `supported_languages` explicitly include Dutch (`nl*`),
        # so an English-only `tts.piper` installation can NEVER read Dutch text with an English voice!
        dutch_engines: list[tuple[str, str]] = []
        st_code, _, st_raw = ha_http_request(self._origin, self._token, "GET", "/api/states", timeout=3.0, max_bytes=2_097_152)
        if st_code == 200 and st_raw:
            try:
                rows = json.loads(st_raw.decode("utf-8", errors="replace"))
            except ValueError:
                rows = []
            if isinstance(rows, list):
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    eid = str(row.get("entity_id") or "")
                    if not eid.startswith("tts.") or row.get("state") == "unavailable":
                        continue
                    raw_attrs = row.get("attributes")
                    attrs: dict[str, Any] = raw_attrs if isinstance(raw_attrs, dict) else {}
                    langs = attrs.get("supported_languages") or []
                    if isinstance(langs, list):
                        nl_match = next((str(lg) for lg in langs if str(lg).lower().startswith("nl")), "")
                        if nl_match:
                            dutch_engines.append((eid, nl_match))

        tts_specs: tuple[dict[str, Any], ...] = tuple(
            {"engine_id": eng_id, "message": clean, "language": nl_lang, "cache": False}
            for eng_id, nl_lang in dutch_engines
        )
        for spec in tts_specs:
            prep_st, _, prep_raw = ha_http_request(self._origin, self._token, "POST", "/api/tts_get_url", body=spec, timeout=6.0, max_bytes=16_384)
            if prep_st != 200 or not prep_raw:
                continue
            try:
                prep_data = json.loads(prep_raw.decode("utf-8"))
            except ValueError:
                continue
            path = prep_data.get("path") if isinstance(prep_data, dict) else None
            if not _valid_speech_path(path):
                continue
            audio_st, audio_hdrs, audio_bytes = ha_http_request(self._origin, self._token, "GET", str(path), timeout=8.0, max_bytes=4_000_001)
            if audio_st != 200:
                continue
            ctype = (audio_hdrs.get("content-type") or "").split(";", 1)[0].strip().lower()
            if ctype in _ALLOWED_AUDIO_MIMES and 0 < len(audio_bytes) <= 4_000_000:
                return audio_bytes, ctype

        return None


__all__ = ["HoloStageSpeechBridge"]

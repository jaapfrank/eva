"""Zero-retention Visual Cortex adapter for Eva HoloStage & Eva Pocket camera co-pilot.

Strips EXIF/metadata in memory, prefers local vision when reachable, and falls back to
Eva's configured stateless Responses lease (`store=False`) strictly as a factual visual
perception organ (`V1/V4`) — never persisting raw frames and never acting as a second brain.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any

import httpx2

from eva.adapters.credentials.runtime_files import read_shared_runtime_file_bytes
from eva.adapters.local_tokenizer import native_text
from eva.adapters.model.openai_endpoint import responses_base_url

MAX_VISION_IMAGE_BYTES = 1_250_000
MAX_VISION_SSE_BYTES = 262_144
DEFAULT_CODEX_VISION_ENDPOINT = "https://chatgpt.com/backend-api/codex/responses"
DEFAULT_CODEX_VISION_MODEL = "gpt-6.2-astra"

_MODEL_LEASE_OWNER_UID = 1000
_MODEL_LEASE_READER_GID = 65532
_MODEL_LEASE_FILE_MODE = 0o640
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_VISUAL_PERCEPTION_INSTRUCTIONS = (
    "Fungeer uitsluitend als feitelijk visueel waarnemingsorgaan voor Eva. "
    "Beschrijf beknopt, helder en feitelijk in het Nederlands (maximaal 110 woorden) "
    "wat daadwerkelijk zichtbaar is op dit beeld: belangrijke voorwerpen, producten, "
    "zichtbare tekst/etiketten/foutcodes, aantallen en toestand. "
    "Benoem onzekerheid eerlijk als iets onscherp of deels zichtbaar is. "
    "Raad geen persoonsidentiteiten en spreek de gebruiker niet zelf aan."
)


@dataclass(frozen=True, slots=True)
class VisualPerceptionReceipt:
    """Bounded factual scene observation produced from a sanitized in-memory frame."""

    summary_nl: str
    image_sha256: str
    media_type: str
    sanitized_bytes: int
    backend: str
    model: str
    latency_ms: float
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None


class HoloStageVisionError(RuntimeError):
    """Safe, scrubbed visual perception error suitable for API/UI handling."""

    def __init__(self, category: str, detail_nl: str) -> None:
        self.category = category
        self.detail_nl = detail_nl
        super().__init__(detail_nl)


def sanitize_visual_frame_bytes(raw_bytes: bytes, media_type: str) -> tuple[bytes, str, str]:
    """Validate JPEG/PNG structure and strip EXIF/GPS/comment metadata in memory."""
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise ValueError("Camerabeeld ontbreekt of is ongeldig")
    buf = bytes(raw_bytes)
    if len(buf) < 64:
        raise ValueError("Camerabeeld is te klein of leeg")
    if len(buf) > MAX_VISION_IMAGE_BYTES:
        raise ValueError("Camerabeeld overschrijdt de limiet van 1,25 MB")

    norm_mime = (media_type or "").split(";", 1)[0].strip().lower()
    if norm_mime in ("", "image/jpg"):
        norm_mime = "image/jpeg"

    if norm_mime not in ("image/jpeg", "image/png"):
        raise ValueError("Alleen JPEG- en PNG-camerabeelden worden ondersteund")
    from eva_text_rs import camera_frame
    clean = camera_frame(buf, norm_mime == "image/png")
    return clean, norm_mime, hashlib.sha256(clean).hexdigest()


def _is_local_http_endpoint(raw_url: str) -> bool:
    return native_text().vision_origin(raw_url.strip(), False, False)


def _load_lease_credentials(auth_file: Path) -> tuple[str, str]:
    try:
        raw = read_shared_runtime_file_bytes(
            str(auth_file),
            setting_name="HoloStage vision model access lease",
            owner_uid=_MODEL_LEASE_OWNER_UID,
            reader_gid=_MODEL_LEASE_READER_GID,
            required_mode=_MODEL_LEASE_FILE_MODE,
        )
        if len(raw) > 16_384:
            raise HoloStageVisionError(
                "credentials",
                "Visuele modeltoegang overschrijdt de veilige bestandsgrootte",
            )
        parsed = json.loads(raw.decode("utf-8"))
    except HoloStageVisionError:
        raise
    except (OSError, RuntimeError, UnicodeDecodeError, ValueError):
        raise HoloStageVisionError(
            "credentials",
            "Visuele modeltoegang kon niet veilig worden gelezen",
        ) from None
    if not isinstance(parsed, dict) or parsed.get("contract") != "EvaModelAccessLease/v1":
        raise HoloStageVisionError("credentials", "Visuele modeltoegang heeft een ongeldig leasecontract")
    src_hash = parsed.get("source_sha256")
    tok = parsed.get("access_token")
    acct = parsed.get("account_id")
    if (
        not isinstance(src_hash, str)
        or _SHA256_RE.fullmatch(src_hash) is None
        or not isinstance(tok, str)
        or not tok.strip()
        or not isinstance(acct, str)
        or not acct.strip()
    ):
        raise HoloStageVisionError("credentials", "Visuele modeltoegang mist geldige referenties")
    return tok.strip(), acct.strip()


class HoloStageVisionBridge:
    """Stateless, zero-retention visual scene analyzer for Eva HoloStage & Eva Pocket."""

    def __init__(
        self,
        *,
        local_vision_url: str | None = None,
        local_vision_model: str | None = None,
        codex_endpoint: str = DEFAULT_CODEX_VISION_ENDPOINT,
        codex_model: str = DEFAULT_CODEX_VISION_MODEL,
        credential_loader: Callable[[], tuple[str, str]] | None = None,
        http_transport: httpx2.BaseTransport | None = None,
    ) -> None:
        clean_local = (local_vision_url or "").strip().rstrip("/")
        self._local_url = clean_local if clean_local and _is_local_http_endpoint(clean_local) else ""
        self._local_model = (local_vision_model or "").strip()[:160]
        responses_base_url(codex_endpoint, invalid_error="Vision endpoint must end in /responses")
        self._codex_endpoint = codex_endpoint.strip()
        self._codex_model = (codex_model or DEFAULT_CODEX_VISION_MODEL).strip()[:120]
        self._credential_loader = credential_loader
        self._http_transport = http_transport

    @classmethod
    def from_runtime_settings(cls, settings: Any = None) -> "HoloStageVisionBridge":
        local_url = os.environ.get("EVA_LOCAL_VISION_URL", "").strip()
        local_model = os.environ.get("EVA_LOCAL_VISION_MODEL", "").strip()
        raw_auth = (
            getattr(settings, "conversation_auth_file", None)
            or os.environ.get("EVA_CONVERSATION_AUTH_FILE", "")
        )
        auth_path = Path(str(raw_auth)) if raw_auth else None
        codex_model = (
            getattr(settings, "conversation_model", None)
            or os.environ.get("EVA_CONVERSATION_MODEL")
            or DEFAULT_CODEX_VISION_MODEL
        )
        loader: Callable[[], tuple[str, str]] | None = None
        if auth_path is not None and auth_path.is_absolute():
            loader = lambda p=auth_path: _load_lease_credentials(p)
        return cls(
            local_vision_url=local_url,
            local_vision_model=local_model,
            codex_model=str(codex_model),
            credential_loader=loader,
        )

    @property
    def available(self) -> bool:
        return bool((self._local_url and self._local_model) or self._credential_loader is not None)

    def analyze_frame(
        self,
        raw_bytes: bytes,
        *,
        media_type: str = "image/jpeg",
        focus_hint: str = "",
    ) -> VisualPerceptionReceipt:
        """Sanitize an in-memory camera frame and return a bounded Dutch visual observation."""
        clean_bytes, clean_mime, sha256_hex = sanitize_visual_frame_bytes(raw_bytes, media_type)
        return native_text().vision_analyze(
            self, clean_bytes, clean_mime, sha256_hex, focus_hint or "", sys.modules[__name__],
        )

    def _try_local_vision(self, data_uri: str, prompt_nl: str) -> str | None:
        body = native_text().vision_body(data_uri, self._local_model, prompt_nl, _VISUAL_PERCEPTION_INSTRUCTIONS, False)
        if self._local_url.endswith("/chat/completions"):
            target_url = self._local_url
        elif self._local_url.endswith("/v1"):
            target_url = f"{self._local_url}/chat/completions"
        else:
            target_url = f"{self._local_url}/v1/chat/completions"
        try:
            with httpx2.Client(
                transport=self._http_transport,
                timeout=httpx2.Timeout(12.0, connect=1.5),
                follow_redirects=False,
                trust_env=False,
            ) as client:
                with client.stream("POST", target_url, json=body) as resp:
                    if resp.status_code != 200:
                        return None
                    raw = bytearray()
                    for chunk in resp.iter_bytes():
                        raw.extend(chunk)
                        if len(raw) > 32_768:
                            return None
            parsed = json.loads(raw.decode("utf-8"))
            content = str(parsed["choices"][0]["message"]["content"] or "").strip()
            clean = re.sub(r"\s+", " ", content)[:900]
            return clean if clean else None
        except Exception:
            return None

    def _analyze_via_stateless_codex(
        self,
        data_uri: str,
        prompt_nl: str,
    ) -> tuple[str, int | None, int | None, int | None]:
        assert self._credential_loader is not None
        req_body = native_text().vision_body(data_uri, self._codex_model, prompt_nl, _VISUAL_PERCEPTION_INSTRUCTIONS, True)
        try:
            access_token, account_id = self._credential_loader()
            headers = {
                "Authorization": f"Bearer {access_token}",
                "OpenAI-Account-ID": account_id,
                "OpenAI-Beta": "responses=experimental",
                "Accept": "text/event-stream",
                "Accept-Encoding": "identity",
                "Origin": "https://chatgpt.com",
                "User-Agent": "codex_cli_rs/0.172.0 (Eva)",
                "originator": "codex_cli_rs",
                "session-id": "eva-holostage-vision-v2",
                "Content-Type": "application/json",
            }
            with httpx2.Client(
                transport=self._http_transport,
                timeout=httpx2.Timeout(22.0, connect=6.0),
                follow_redirects=False,
                trust_env=False,
            ) as client:
                with client.stream("POST", self._codex_endpoint, headers=headers, json=req_body) as resp:
                    if resp.status_code == 429:
                        raise HoloStageVisionError(
                            "rate_limited",
                            "De beeldanalyse wordt tijdelijk begrensd; probeer het over enkele seconden opnieuw.",
                        )
                    if resp.status_code in (401, 403):
                        raise HoloStageVisionError(
                            "credentials",
                            "De modeltoegang voor beeldanalyse is verlopen of geweigerd.",
                        )
                    if resp.status_code != 200:
                        raise HoloStageVisionError(
                            "upstream",
                            f"Beeldanalyse mislukt (HTTP {resp.status_code}).",
                        )

                    return native_text().vision_read(resp.iter_bytes(), MAX_VISION_SSE_BYTES, HoloStageVisionError)
        except HoloStageVisionError:
            raise
        except httpx2.TimeoutException:
            raise HoloStageVisionError(
                "deadline",
                "Het analyseren van het camerabeeld duurde te lang.",
            ) from None
        except Exception:
            raise HoloStageVisionError(
                "unavailable",
                "Beeldanalyse is tijdelijk niet bereikbaar.",
            ) from None

__all__ = [
    "HoloStageVisionBridge",
    "HoloStageVisionError",
    "MAX_VISION_IMAGE_BYTES",
    "VisualPerceptionReceipt",
    "sanitize_visual_frame_bytes",
]

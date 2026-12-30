"""Thin HTTP adapter for Eva's self-hosted Hindsight memory engine.

Hindsight owns semantic memory: it extracts, consolidates and recalls memories
from stable conversation documents.  Eva keeps operational conversations and
effect receipts in its own database, but does not maintain a second semantic
fact store on this runtime path.

The older ``project_current``/``recall_candidates`` methods remain temporarily
available for frozen migration evidence.  New runtime code uses
``retain_conversation`` and ``recall_for_presence`` directly.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
import importlib
import json
import logging
import os
from pathlib import Path
import re
import socket
import ssl
import tempfile
import threading
import time
import urllib.parse
from uuid import UUID, uuid4
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable, Literal, Protocol

from eva.adapters.local_tokenizer import from_verified_bytes, idle_tokenizer, native_recall_text
from eva.application.task_runtime import engine
from eva.application.memory import (
    ConversationMemoryDocument,
    MemoryRetentionReceipt,
    PresenceMemory,
    RecallCurrentFacts,
    RememberFact,
    SemanticMemoryProviderError,
)
from eva.application.memory_audience import (
    MemoryAudience,
    HouseholdConsentReference,
    TelegramGroupConsentReference,
)
from eva.contracts.canonical_json import canonical_json_bytes, canonical_sha256
from eva.contracts.memory import MemoryRecall
from eva.application.preference_feedback import PrivateSources


_RECALL_QUERY_TOKEN_LIMIT = 500
_RECALL_ENCODING_URL = "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken"

_HS_POOL_LOCK = threading.Lock()
_HS_SHARED_CLIENT: Any | None = None
_HS_HTTPX_MOD: Any | None = None
_HS_HTTPX_LOADED = False


def _load_httpx_module() -> Any | None:
    global _HS_HTTPX_MOD, _HS_HTTPX_LOADED
    if _HS_HTTPX_LOADED:
        return _HS_HTTPX_MOD
    with _HS_POOL_LOCK:
        if _HS_HTTPX_LOADED:
            return _HS_HTTPX_MOD
        try:
            for mod_name in ("httpx", "httpx2"):
                try:
                    _HS_HTTPX_MOD = importlib.import_module(mod_name)
                    return _HS_HTTPX_MOD
                except Exception:
                    continue
            return None
        finally:
            _HS_HTTPX_LOADED = True


def _parse_hindsight_origin(base_url: str) -> tuple[str, str] | None:
    """Validate an absolute HTTP(S) Hindsight base URL and return `(origin, base_path)` or None."""
    raw = str(base_url or "").strip().rstrip("/")
    if not raw or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        return None
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    if parsed.query or parsed.fragment or parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return None
    if ".." in parsed.path or "\\" in parsed.path:
        return None
    try:
        raw_port = parsed.port
    except ValueError:
        return None
    if raw_port is not None and raw_port <= 0:
        return None
    host = parsed.hostname
    host_fmt = f"[{host}]" if ":" in host else host
    port = raw_port if raw_port is not None else (443 if parsed.scheme == "https" else 80)
    return f"{parsed.scheme}://{host_fmt}:{port}", parsed.path.rstrip("/")


def _get_pooled_hindsight_client(_origin: str = "") -> Any | None:
    """Return one process-wide keep-alive `httpx`/`httpx2` Client (per-origin pooling, zero eviction race)."""
    global _HS_SHARED_CLIENT
    client = _HS_SHARED_CLIENT
    if client is not None:
        return client
    httpx_mod = _load_httpx_module()
    if httpx_mod is None:
        return None
    with _HS_POOL_LOCK:
        if _HS_SHARED_CLIENT is None:
            _HS_SHARED_CLIENT = httpx_mod.Client(
                follow_redirects=False,
                trust_env=False,
                limits=httpx_mod.Limits(max_connections=16, max_keepalive_connections=8, keepalive_expiry=45.0),
            )
        return _HS_SHARED_CLIENT


def _stdlib_hindsight_request(
    origin: str,
    full_path: str,
    method: str,
    headers: dict[str, str],
    raw_body: bytes | None,
    timeout: float,
    max_bytes: int,
) -> tuple[int, bytes]:
    parsed = urllib.parse.urlsplit(origin)
    is_https = parsed.scheme == "https"
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if is_https else 80)
    conn = (
        http.client.HTTPSConnection(host, port=port, timeout=timeout, context=ssl.create_default_context())
        if is_https
        else http.client.HTTPConnection(host, port=port, timeout=timeout)
    )
    try:
        conn.request(method.upper(), full_path, body=raw_body, headers=headers)
        resp = conn.getresponse()
        return int(resp.status), resp.read(max_bytes + 1)
    finally:
        conn.close()


def hindsight_http_json_request(
    base_url: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    timeout: float = 2.5,
    max_bytes: int = 262_144,
) -> tuple[int, dict[str, Any]]:
    """Fail-closed pooled JSON HTTP(S) request to Hindsight (`follow_redirects=False`, `trust_env=False`)."""
    parsed_origin = _parse_hindsight_origin(base_url)
    if parsed_origin is None:
        return 0, {}
    if not isinstance(path, str) or not path.startswith("/") or any(bad in path for bad in ("..", "\\", "\r", "\n", "\x00")):
        return 0, {}
    origin, base_path = parsed_origin
    full_path = f"{base_path}{path}"
    full_url = f"{origin}{full_path}"
    headers: dict[str, str] = {"Accept": "application/json"}
    try:
        raw_body: bytes | None = None
        if body is not None:
            raw_body = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        client = _get_pooled_hindsight_client(origin)
        if client is not None:
            with client.stream(method.upper(), full_url, content=raw_body, headers=headers, timeout=timeout) as resp:
                status = int(resp.status_code)
                if 300 <= status <= 399:
                    return 0, {}
                buf = bytearray()
                for chunk in resp.iter_bytes():
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        return 0, {}
                raw_out = bytes(buf)
        else:
            status, raw_out = _stdlib_hindsight_request(origin, full_path, method, headers, raw_body, timeout, max_bytes)
            if 300 <= status <= 399 or len(raw_out) > max_bytes:
                return 0, {}
        decoded = json.loads(raw_out.decode("utf-8")) if raw_out else {}
        return status, decoded if isinstance(decoded, dict) else {}
    except Exception:
        return 0, {}
_RECALL_ENCODING_SHA256 = "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"


@idle_tokenizer
def _recall_tokenizer() -> Any:
    """Use the same verified local vocabulary cache as conversation admission."""
    cache_directory = os.environ.get("TIKTOKEN_CACHE_DIR") or str(
        Path(__file__).parent.parent / "model" / "tokenizer_data"
    )
    cache_path = Path(cache_directory) / hashlib.sha1(_RECALL_ENCODING_URL.encode()).hexdigest()
    try:
        data = cache_path.read_bytes()
        if hashlib.sha256(data).hexdigest() != _RECALL_ENCODING_SHA256:
            raise ValueError("tokenizer data hash differs")
    except (OSError, ValueError) as error:
        raise HindsightProjectionProtocolError("recall tokenizer data unavailable or differs") from error
    return from_verified_bytes(data, name="cl100k_base")


def _bounded_recall_query(text: str) -> str:
    """Fit Hindsight's query limit; leave the full task and anchor extraction intact.

    Keep both ends of a long search query. This is a retrieval approximation,
    not a replacement for the original user instruction or stored conversation.
    """
    if len(text) <= _RECALL_QUERY_TOKEN_LIMIT and len(text.encode("utf-8")) <= _RECALL_QUERY_TOKEN_LIMIT:
        return text
    return native_recall_text(_recall_tokenizer(), text, _RECALL_QUERY_TOKEN_LIMIT)


_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_LOGGER = logging.getLogger(__name__)

_PROJECTION_VERSION = "hindsight-0.9.1-v1"
_ANCHOR_TOKEN = re.compile(r"(?u)\b[^\W_][\w-]{5,63}\b")
# These Dutch grammatical/time words qualify by length, but do not identify a
# topic on their own. Keep them in the full question: expanding e.g. "gisteren"
# separately discards what happened and can promote unrelated older memories.
# Deliberately narrower than a general stopword list ("buiten" is a real topic).
# Explicit bound/planned concepts bypass this filter, including these words.
_IMPLICIT_ANCHOR_NON_TOPICS = frozenset({
    "vandaag", "gisteren", "eergisteren", "morgen", "overmorgen",
    "vanochtend", "vanmiddag", "vanavond", "vannacht", "destijds",
    "gedaan", "geweest", "geworden", "hebben", "hadden", "worden",
    "werden", "kunnen", "konden", "moeten", "moesten", "zullen",
    "zouden", "willen", "wilden", "wanneer", "waarom", "hoeveel",
    "welke", "iemand", "iedereen", "niemand", "jezelf", "mijzelf",
    "jijzelf", "onszelf", "zichzelf", "jullie", "eigenlijk", "misschien",
    "andere", "anders", "dezelfde", "hetzelfde", "allemaal",
    "daarmee", "daarover", "daarvoor", "daardoor", "hiermee", "hierover",
    "hiervoor", "hierdoor", "waarmee", "waarover", "waarvoor", "waardoor",
    "bedoel", "bedoelt", "bedoelde", "bedoelden", "bedoelen",
    "vertel", "vertelt", "vertelde", "vertelden", "vertellen",
    "denken", "dachten", "gedacht", "zeggen", "gezegd",
    "vragen", "vroegen", "gevraagd", "wachten", "wachtte", "wachtten",
    "begrijp", "begrijpt", "begreep", "begrepen", "begrijpen",
    "herinner", "herinnert", "herinnerde", "herinnerden", "herinneren",
})
_PLANNED_QUERY_MARKER = "Semantische zoekconcepten:"
_BOUND_QUERY_MARKER = "Gebonden retrieval-ankers:"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_OBSERVATION_EVIDENCE_PREFIX = "observation-binding:"
_UNVERIFIED_PRINCIPAL_PREFIXES = (
    "household-device:",
    "household:",
    "satellite:",
    "device:",
    "guest",
    "gast",
    "unknown",
    "anonymous",
    "unverified:",
)


def is_verified_person_principal(principal_id: str) -> bool:
    """Return True only when principal_id identifies a specific recognized person rather than a shared room device or guest."""
    normalized = principal_id.strip().lower()
    if not normalized:
        return False
    return not normalized.startswith(_UNVERIFIED_PRINCIPAL_PREFIXES)


class HindsightProjectionError(SemanticMemoryProviderError):
    """Base error for the replaceable Hindsight projection."""


class HindsightProjectionUnavailable(HindsightProjectionError):
    """The projection could not be reached before its deadline."""


class HindsightProjectionProtocolError(HindsightProjectionError):
    """The projection returned an invalid or contradictory response."""


class HindsightMemoryScopeError(HindsightProjectionError):
    """A retain or recall crossed its admitted person/install scope."""


class ActiveHouseholdConsentResolver(Protocol):
    def active_reference(
        self, *, principal_id: str, household_id: str, now: datetime
    ) -> HouseholdConsentReference | None: ...


class ActiveGroupConsentResolver(Protocol):
    """The durable, current source of group-memory permission."""

    def active_reference(
        self, *, principal_id: str, group_chat_id: str, now: datetime
    ) -> TelegramGroupConsentReference | None: ...


@dataclass(frozen=True, slots=True)
class HindsightProjectionConfig:
    base_url: str
    bank_namespace: str = "eva2"
    extraction_mode: Literal["concise", "verbose", "verbatim"] = "concise"
    timeout_seconds: float = 120.0
    maximum_candidates: int = 128
    recall_budget: Literal["low", "mid", "high"] = "low"
    recall_max_tokens: int = 2048
    recall_node_budget: int = 40
    minimum_final_score: float = 0.05
    exact_binding_minimum_final_score: float = 0.02

    def __post_init__(self) -> None:
        if _parse_hindsight_origin(self.base_url) is None:
            raise ValueError("Hindsight base URL must be absolute HTTP(S) without credentials or query")
        if not self.bank_namespace or len(self.bank_namespace) > 32:
            raise ValueError("Hindsight bank namespace is invalid")
        if not 0 < self.timeout_seconds <= 600:
            raise ValueError("Hindsight timeout must be between 0 and 600 seconds")
        if not 1 <= self.maximum_candidates <= 256:
            raise ValueError("Hindsight candidate limit must be between 1 and 256")
        if self.recall_budget not in {"low", "mid", "high"}:
            raise ValueError("Hindsight recall budget is invalid")
        if not 2_000 <= self.recall_max_tokens <= 4_000:
            raise ValueError("Hindsight recall token budget must be 2000..4000")
        if not 20 <= self.recall_node_budget <= 100:
            raise ValueError("Hindsight recall node budget must be 20..100")
        if not 0.0 < self.minimum_final_score <= 1.5:
            raise ValueError("Hindsight recall score floor must be within 0..1.5")
        if not (
            0.0 < self.exact_binding_minimum_final_score <= self.minimum_final_score
        ):
            raise ValueError(
                "Hindsight exact-binding score floor must be within the general floor"
            )


@dataclass(frozen=True, slots=True)
class HindsightProjectionReceipt:
    bank_id: str
    fact_id: str
    document_id: str
    disposition: str


@dataclass(frozen=True, slots=True)
class BackgroundReflectionReceipt:
    bank_id: str
    mental_model_id: str
    disposition: Literal["created", "refreshed"]
    operation_id: str | None
    before_content_sha256: str | None = None
    after_content_sha256: str | None = None
    source_evidence_sha256: str | None = None
    source_fact_count: int = 0
    observation_error_type: str | None = None


@dataclass(frozen=True, slots=True)
class ProjectedRecall:
    query: RecallCurrentFacts
    backend: str
    fallback_reason: str | None = None


def _canonical_timestamp(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise HindsightProjectionProtocolError(
            "Hindsight returned an invalid memory timestamp"
        ) from error
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class HindsightMemoryEngine:
    """Small HTTP adapter around a self-hosted Hindsight memory bank."""

    def __init__(
        self,
        config: HindsightProjectionConfig,
        *,
        active_group_consent_resolver: ActiveGroupConsentResolver | None = None,
        active_household_consent_resolver: ActiveHouseholdConsentResolver | None = None,
        private_alias_resolver: Callable[[RecallCurrentFacts], tuple[str, ...]] | None = None,
        private_source_resolver: Callable[[RecallCurrentFacts, tuple[tuple[str, str, str], ...]], tuple[dict[str, Any], ...] | PrivateSources] | None = None,
        development_projection: Any | None = None,
        exchange_context_resolver: Callable[[ConversationMemoryDocument], str | None] | None = None,
        person_card_file: Path | None = None,
        private_shield: Callable[[], bool] | None = None,
        person_card_owner_principal_id: str | None = None,
        person_card_tenant_id: str | None = None,
        person_card_installation_id: str | None = None,
        skip_unchanged_reflections: bool = False,
    ) -> None:
        self._presence = importlib.import_module("eva_text_rs")
        if not all(callable(getattr(self._presence, name, None)) for name in (
            "presence_lookup", "presence_store", "presence_forget",
        )):
            raise ImportError("Incomplete Eva memory cache library")
        self._development_projection = development_projection
        self._private_alias_resolver = private_alias_resolver
        self._private_source_resolver = private_source_resolver
        self._exchange_context_resolver = exchange_context_resolver
        self._person_card_file = person_card_file
        self._private_shield = private_shield
        self._person_card_pending = False
        self._person_card_owner_principal_id = person_card_owner_principal_id
        self._person_card_tenant_id = person_card_tenant_id
        self._person_card_installation_id = person_card_installation_id
        self._skip_unchanged_reflections = skip_unchanged_reflections
        self._config = config
        self._base_url = config.base_url.rstrip("/")
        self._known_banks: set[str] = set()
        self._cache_lock = threading.Lock()
        self._fast_presence_cache: dict[str, tuple[float, PresenceMemory]] = {}
        self._fast_presence_generation = 0
        self._retain_generation_by_bank: dict[str, int] = {}
        self._settled_reflection_gen: dict[tuple[str, str], int] = {}
        self._person_card_refresh_inflight = False
        self._person_card_last_refreshed_mono = 0.0
        self._derivative_lock = threading.RLock()
        self._active_group_consent_resolver = active_group_consent_resolver
        self._active_household_consent_resolver = active_household_consent_resolver

    def _bank_id(self, tenant_id: str, installation_id: str) -> str:
        raw = canonical_json_bytes(
            [self._config.bank_namespace, tenant_id, installation_id]
        )
        digest = hashlib.sha256(raw).hexdigest()
        return f"{self._config.bank_namespace}-{digest[:32]}"

    @staticmethod
    def _person_tag(principal_id: str) -> str:
        digest = hashlib.sha256(principal_id.encode("utf-8")).hexdigest()
        return f"eva-person-{digest[:32]}"

    @staticmethod
    def _style_scope_tag(principal_id: str) -> str:
        digest = hashlib.sha256(principal_id.encode("utf-8")).hexdigest()
        return f"eva-style-person-{digest[:32]}"

    @staticmethod
    def _group_tag(group_chat_id: str) -> str:
        digest = hashlib.sha256(group_chat_id.encode("utf-8")).hexdigest()
        return f"eva-telegram-group-{digest[:32]}"

    @staticmethod
    def _household_tag(household_id: str) -> str:
        digest = hashlib.sha256(household_id.encode("utf-8")).hexdigest()
        return f"eva-household-{digest[:32]}"

    def _resolve_active_household_reference(
        self, *, principal_id: str, household_id: str
    ) -> HouseholdConsentReference | None:
        resolver = self._active_household_consent_resolver
        if resolver is None:
            raise HindsightMemoryScopeError("household memory has no active mandate resolver")
        try:
            return resolver.active_reference(principal_id=principal_id, household_id=household_id,
                now=datetime.now(tz=timezone.utc).replace(microsecond=0))
        except Exception as error:
            raise HindsightMemoryScopeError("household memory mandate could not be resolved") from error

    def _household_admitted(self, audience: MemoryAudience) -> bool:
        assert audience.household_id is not None
        assert audience.household_consent_ref is not None
        return self._resolve_active_household_reference(
            principal_id=audience.principal_id, household_id=audience.household_id,
        ) == audience.household_consent_ref

    def _require_active_group_audience(
        self, audience: MemoryAudience
    ) -> TelegramGroupConsentReference:
        """Resolve the live grant and bind it to the durable document audience."""

        if audience.kind != "telegram_group":
            raise HindsightMemoryScopeError("memory audience is not a Telegram group")
        if self._active_group_consent_resolver is None:
            raise HindsightMemoryScopeError(
                "Telegram group memory has no active consent resolver"
            )
        assert audience.group_chat_id is not None
        assert audience.consent_ref is not None
        active = self._resolve_active_group_reference(
            principal_id=audience.principal_id,
            group_chat_id=audience.group_chat_id,
        )
        if active != audience.consent_ref:
            raise HindsightMemoryScopeError(
                "Telegram group memory consent is not active and exact"
            )
        return active

    def _resolve_active_group_reference(
        self, *, principal_id: str, group_chat_id: str
    ) -> TelegramGroupConsentReference | None:
        if self._active_group_consent_resolver is None:
            raise HindsightMemoryScopeError(
                "Telegram group memory has no active consent resolver"
            )
        now = datetime.now(tz=timezone.utc).replace(microsecond=0)
        try:
            return self._active_group_consent_resolver.active_reference(
                principal_id=principal_id,
                group_chat_id=group_chat_id,
                now=now,
            )
        except Exception as error:
            raise HindsightMemoryScopeError(
                "Telegram group memory consent could not be resolved"
            ) from error

    @staticmethod
    def _empty_presence(query: RecallCurrentFacts) -> PresenceMemory:
        return PresenceMemory(
            recall=MemoryRecall(
                schema_version=1,
                contract="MemoryRecall/v1",
                recall_id=query.recall_id,
                query_purpose=query.query_purpose,
                tenant_id=query.tenant_id,
                principal_id=query.principal_id,
                conversation_id=query.conversation_id,
                project_id=query.project_id,
                requested_valid_at=query.requested_valid_at,
                admitted_fact_ids_sha256=canonical_sha256([]),
                selected=[],
                excluded_reasons={},
                projection_version=_PROJECTION_VERSION,
                scope_sha256=canonical_sha256(query.scope),
                created_at=query.requested_valid_at,
            ),
            confirmed_facts=(),
            style_mirror=None,
        )

    @staticmethod
    def _fast_presence_key(query: RecallCurrentFacts) -> str:
        audience = canonical_sha256([
            query.tenant_id, query.installation_id,
            query.principal_id, query.audience.audience_id,
        ])
        request = canonical_sha256([
            query.query_text, query.requested_valid_at, query.query_purpose,
            list(query.allowed_privacy_classes), list(query.subject_ids),
            query.maximum_facts, query.scope,
        ])
        return f"{audience}:{request}"

    def _private_recall_principals(self, query: RecallCurrentFacts) -> tuple[str, ...]:
        """Resolve current private aliases; failed authority never widens recall."""
        if query.audience.kind != "private_person" or self._private_alias_resolver is None:
            return (query.principal_id,)
        try:
            aliases = self._private_alias_resolver(query)
        except Exception:
            return (query.principal_id,)
        return tuple(sorted({query.principal_id, *aliases}))

    def read_style_context(self, query: RecallCurrentFacts) -> str | None:
        """Read the same private style mirror without semantic history retrieval."""
        if not query.subject_ids or query.principal_id not in query.subject_ids:
            raise HindsightMemoryScopeError(
                "memory recall must include the admitted principal"
            )
        if query.audience.kind != "private_person":
            return None
        shield = self._private_shield
        if self._private_source_resolver is not None or (shield and shield()):
            return None
        self._require_private_recall_audience(query)
        principals = self._private_recall_principals(query)
        bank_id = self.ensure_bank(query.tenant_id, query.installation_id)
        style = self._recall_style_mirror(bank_id, query.principal_id)
        if principals != self._private_recall_principals(query):
            return None
        return None if shield and shield() else style

    def refresh_owner_person_card(
        self,
        *,
        tenant_id: str | None = None,
        installation_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Refresh only the configured installation's owner projection."""
        card_path, owner_id = self._person_card_file, self._person_card_owner_principal_id
        resolved_tenant = self._person_card_tenant_id
        resolved_installation = self._person_card_installation_id
        if (card_path is None or not owner_id or not owner_id.strip()
                or not resolved_tenant or not resolved_tenant.strip()
                or not resolved_installation or not resolved_installation.strip()
                or tenant_id not in (None, resolved_tenant)
                or installation_id not in (None, resolved_installation)):
            return None
        with self._cache_lock:
            generation = self._fast_presence_generation
        now_iso = datetime.now(tz=timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
        query = RecallCurrentFacts(
            recall_id=f"owner-person-card:{uuid4()}", installation_id=resolved_installation,
            tenant_id=resolved_tenant, principal_id=owner_id,
            audience=MemoryAudience.private_person(principal_id=owner_id),
            conversation_id=owner_id if owner_id.startswith("telegram:") else f"owner-person-card:{owner_id}",
            project_id=None, query_purpose="owner_person_card", requested_valid_at=now_iso,
            scope={"kind": "private_person", "principal_id": owner_id}, subject_ids=(owner_id,),
            query_text="Persoon en gezin, communicatievoorkeuren, slim huis, lopende projecten en afspraken",
            maximum_facts=16,
        )
        if self._private_source_resolver is None:
            payload = self._standalone_person_card(query)
        else:
            from eva.application.human_understanding import owner_card_evidence
            current = self._with_private_sources(query, self._empty_presence(query))
            payload = owner_card_evidence(current, resolved_installation)
        card_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".owner-person-card-", suffix=".tmp", dir=card_path.parent)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
            with self._derivative_lock, self._cache_lock:
                if generation != self._fast_presence_generation:
                    return None
                os.replace(tmp_path, card_path)
                self._person_card_last_refreshed_mono = time.monotonic()
        finally:
            tmp_path.unlink(missing_ok=True)
        return payload

    def _standalone_person_card(self, query: RecallCurrentFacts) -> dict[str, Any]:
        """Legacy Hindsight-only export for installations without a journal."""
        recalled = self.recall_for_presence(query)
        style_mirror = self.read_style_context(query)
        facts: list[str] = []
        seen_norm: set[str] = set()
        for fact in recalled.confirmed_facts:
            raw_text = fact.value.get("text") if isinstance(fact.value, dict) else None
            if not isinstance(raw_text, str):
                continue
            cleaned = re.sub(r"\s+", " ", raw_text).strip()
            # Strip trailing English Hindsight metadata tags (e.g. "| Involving: ... | Where: ...")
            cleaned = re.sub(r"\s*\|\s*(?:Involving|Where|When|Context)\s*:.*$", "", cleaned).strip()
            if not cleaned:
                continue
            norm = cleaned.casefold().rstrip(".")
            if norm in seen_norm:
                continue
            seen_norm.add(norm)
            if len(cleaned) > 360:
                cut = cleaned[:360].rsplit(" ", 1)[0].rstrip(" ,;:-")
                cleaned = (cut or cleaned[:360]) + "…"
            facts.append(cleaned)
            if len(facts) >= 14:
                break
        return {
            "contract": "EvaOwnerPersonCard/v1",
            "updated_at": query.requested_valid_at,
            "owner_principal_sha256": hashlib.sha256(query.principal_id.encode("utf-8")).hexdigest(),
            "fact_count": len(facts),
            "facts": facts,
            "style_mirror": style_mirror,
        }

    def _maybe_schedule_person_card_refresh(
        self,
        tenant_id: str | None = None,
        installation_id: str | None = None,
        *,
        force: bool = False,
    ) -> None:
        card_path = self._person_card_file
        owner_id = self._person_card_owner_principal_id
        if card_path is None or not owner_id:
            return
        now_mono = time.monotonic()
        with self._cache_lock:
            if self._person_card_refresh_inflight:
                self._person_card_pending |= force
                return
            if not force and self._person_card_last_refreshed_mono > 0 and (now_mono - self._person_card_last_refreshed_mono) < 900.0:
                return
            if not force and self._private_source_resolver is None:
                try:
                    st = card_path.stat()
                    if (time.time() - st.st_mtime) < 900.0 and st.st_size > 16:
                        self._person_card_last_refreshed_mono = now_mono
                        return
                except OSError:
                    pass
            self._person_card_refresh_inflight = True

        def _worker() -> None:
            try:
                self.refresh_owner_person_card(
                    tenant_id=tenant_id,
                    installation_id=installation_id,
                )
            except Exception:
                _LOGGER.debug("Owner person card background refresh skipped", exc_info=True)
            finally:
                with self._cache_lock:
                    self._person_card_refresh_inflight = False
                    again, self._person_card_pending = self._person_card_pending, False
                if again:
                    self._maybe_schedule_person_card_refresh(force=True)

        threading.Thread(target=_worker, name="eva-person-card", daemon=True).start()

    def read_contact_context(self, query: RecallCurrentFacts) -> PresenceMemory:
        """Read current typed revisions without semantic history or a model call.

        The conversation service keeps its deferred-history marker. Source checks
        run on every turn, so a cold-path summary never delays a correction.
        """
        if not query.subject_ids or query.principal_id not in query.subject_ids:
            raise HindsightMemoryScopeError("memory recall must include the admitted principal")
        if query.audience.kind == "private_person":
            self._require_private_recall_audience(query)
        principals = self._private_recall_principals(query)
        if (
            self._person_card_file is not None
            and query.audience.kind == "private_person"
            and self._person_card_owner_principal_id in principals
        ):
            self._maybe_schedule_person_card_refresh(query.tenant_id, query.installation_id)
        # The native style mirror has no current PG source/revision proof. It
        # cannot serve as a fallback when a fresh correction is pending/erased.
        memory = self._with_private_sources(query, self._empty_presence(query))
        if principals != self._private_recall_principals(query):
            return self._empty_presence(query)
        return memory

    def recall_for_presence_fast(self, query: RecallCurrentFacts) -> PresenceMemory:
        """Supply relevant memory before answering, including the first turn.

        A missing or stale cache entry is not evidence that a person has no
        memories. Cache only the same scoped question and validity time.
        """
        if query.audience.kind != "private_person" or query.project_id is not None:
            return self.recall_for_presence(query)
        if (not query.subject_ids or query.principal_id not in query.subject_ids
                or "observation_binding_sha256" in query.scope):
            return self.recall_for_presence(query)
        if self._private_shield and self._private_shield():
            return self._empty_presence(query)
        principals = self._private_recall_principals(query)
        key = self._fast_presence_key(query) + ":" + canonical_sha256(list(principals))
        with self._cache_lock:
            cached_memory = self._presence.presence_lookup(self._fast_presence_cache, key, time.monotonic())
            generation = self._fast_presence_generation
        if cached_memory is not None:
            # An erased/expired source or revoked binding must not survive in
            # a semantic-recall cache. Resolve exact source authority again.
            return self._with_private_sources(query, cached_memory)
        memory = self.recall_for_presence(query)
        if (self._private_shield and self._private_shield()) or principals != self._private_recall_principals(query):
            return self._empty_presence(query)
        with self._cache_lock:
            if generation == self._fast_presence_generation:
                self._presence.presence_store(self._fast_presence_cache, key, time.monotonic(), memory)
        return memory

    def _with_private_sources(self, query: RecallCurrentFacts, memory: PresenceMemory) -> PresenceMemory:
        """Resolve selected sources and current typed learning on every cache hit."""
        shield = self._private_shield if query.audience.kind == "private_person" else None
        if shield and shield():
            return self._empty_presence(query)
        recall, facts, hint = engine().retention_private(self, query, memory)
        current = replace(memory, recall=recall, confirmed_facts=facts, preference_hint=hint,
            style_mirror=(None if self._private_source_resolver is not None
                and query.audience.kind == "private_person" else memory.style_mirror))
        if self._development_projection is not None:
            from eva.application.housemate_development import with_current_development
            current = with_current_development(current, query, self._development_projection)
        return self._empty_presence(query) if shield and shield() else current

    @staticmethod
    def _project_partition(installation_id: str, project_id: str) -> str:
        digest = hashlib.sha256(project_id.encode("utf-8")).hexdigest()
        return f"{installation_id}:eva-project:{digest[:32]}"

    @staticmethod
    def _observation_partition(
        installation_id: str, observation_binding_sha256: str
    ) -> str:
        if not _SHA256.fullmatch(observation_binding_sha256):
            raise HindsightMemoryScopeError("observation memory binding is invalid")
        return f"{installation_id}:eva-observation:{observation_binding_sha256[:32]}"

    @staticmethod
    def _style_mirror_id(principal_id: str) -> str:
        digest = hashlib.sha256(principal_id.encode("utf-8")).hexdigest()
        return HindsightMemoryEngine._style_mirror_id_from_sha256(digest)

    @staticmethod
    def _style_mirror_id_from_sha256(principal_sha256: str) -> str:
        if not _SHA256.fullmatch(principal_sha256):
            raise HindsightMemoryScopeError(
                "Hindsight derivative principal binding is invalid"
            )
        return f"eva-style-mirror-v1-{principal_sha256[:16]}"

    @staticmethod
    def _recall_query_variants(
        query_text: str, *, query_purpose: str | None = None
    ) -> tuple[str, ...]:
        """Rank lexical anchors only when no explicit concepts were requested."""
        return engine().retention_variants(query_text, query_purpose)

    def _recall_response(
        self,
        bank_id: str,
        person_tag: str | tuple[str, ...],
        query: RecallCurrentFacts,
        query_text: str,
        memory_project_id: str | None,
        memory_observation_binding_sha256: str | None,
    ) -> list[dict[str, Any]]:
        _, response = self._request(
            "POST",
            f"/v1/default/banks/{bank_id}/memories/recall",
            {
                "query": query_text,
                "types": ["world", "experience", "observation"],
                "prefer_observations": False,
                "budget": self._config.recall_budget,
                "max_tokens": self._config.recall_max_tokens,
                "query_timestamp": query.requested_valid_at,
                "tags": list(person_tag) if isinstance(person_tag, tuple) else [person_tag],
                "tags_match": "any_strict" if isinstance(person_tag, tuple) else "all_strict",
                "include": {
                    "entities": {"max_tokens": 256} if query.query_purpose == "owner_memory_view" else None,
                    "chunks": None,
                    # Hindsight observations intentionally omit document metadata.
                    # Source facts carry text as well as provenance. A 256-token
                    # per-observation envelope can omit most contributors and
                    # make a valid multi-source pattern unusable. These bounded
                    # internal receipts are not added separately to model context;
                    # the original-event, audience and context limits still apply.
                    "source_facts": {
                        "max_tokens": 8192,
                        "max_tokens_per_observation": 2048,
                    },
                },
            },
        )
        return engine().retention_response(
            self, response, memory_project_id, memory_observation_binding_sha256
        )

    @staticmethod
    def _observation_source_metadata(
        observation: dict[str, Any], source_facts: dict[str, Any]
    ) -> dict[str, str] | None:
        candidates = HindsightMemoryEngine._observation_source_candidates(observation, source_facts)
        return max(candidates, key=lambda row: row[0])[1] if candidates else None

    @staticmethod
    def _observation_source_candidates(
        observation: dict[str, Any], source_facts: dict[str, Any]
    ) -> list[tuple[str, dict[str, str]]] | None:
        return engine().memory_observation_candidates(observation, source_facts)

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        allowed_statuses: frozenset[int] = frozenset(),
    ) -> tuple[int, dict[str, Any]]:
        data = None
        if body is not None:
            data = json.dumps(
                body,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        parsed_origin = _parse_hindsight_origin(self._base_url)
        if parsed_origin is None:
            raise HindsightProjectionProtocolError("Hindsight base URL is invalid")
        origin, base_path = parsed_origin
        full_path = f"{base_path}{path}"
        full_url = f"{origin}{full_path}"
        req_headers = {"Content-Type": "application/json", "Accept": "application/json"}
        client = _get_pooled_hindsight_client(origin)
        httpx_mod = _load_httpx_module()
        net_errors: tuple[type[BaseException], ...] = (TimeoutError, socket.timeout, OSError, http.client.HTTPException)
        if httpx_mod is not None:
            net_errors = (*net_errors, httpx_mod.TimeoutException, httpx_mod.HTTPError)
        try:
            if client is not None:
                with client.stream(
                    method,
                    full_url,
                    content=data,
                    headers=req_headers,
                    timeout=self._config.timeout_seconds,
                ) as response:
                    status = int(response.status_code)
                    if (status >= 400 or 300 <= status <= 399) and status not in allowed_statuses:
                        if status == 429 or 500 <= status <= 599:
                            raise HindsightProjectionUnavailable(
                                f"Hindsight {method} {path} is unavailable (HTTP {status})"
                            )
                        detail_buf = bytearray()
                        for chunk in response.iter_bytes():
                            remaining = 2048 - len(detail_buf)
                            if remaining <= 0:
                                break
                            detail_buf.extend(chunk[:remaining])
                        detail = bytes(detail_buf).decode("utf-8", errors="replace")
                        raise HindsightProjectionProtocolError(
                            f"Hindsight {method} {path} returned HTTP {status}: {detail}"
                        )
                    buf = bytearray()
                    for chunk in response.iter_bytes():
                        buf.extend(chunk)
                        if len(buf) > _MAX_RESPONSE_BYTES:
                            raise HindsightProjectionProtocolError("Hindsight response is too large")
                    raw = bytes(buf)
            else:
                status, raw = _stdlib_hindsight_request(
                    origin, full_path, method, req_headers, data, self._config.timeout_seconds, _MAX_RESPONSE_BYTES
                )
                if (status >= 400 or 300 <= status <= 399) and status not in allowed_statuses:
                    if status == 429 or 500 <= status <= 599:
                        raise HindsightProjectionUnavailable(
                            f"Hindsight {method} {path} is unavailable (HTTP {status})"
                        )
                    detail = raw[:2048].decode("utf-8", errors="replace")
                    raise HindsightProjectionProtocolError(
                        f"Hindsight {method} {path} returned HTTP {status}: {detail}"
                    )
                if len(raw) > _MAX_RESPONSE_BYTES:
                    raise HindsightProjectionProtocolError("Hindsight response is too large")
        except (HindsightProjectionUnavailable, HindsightProjectionProtocolError):
            raise
        except net_errors as error:
            raise HindsightProjectionUnavailable(
                f"Hindsight {method} {path} is unavailable"
            ) from error
        try:
            decoded = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise HindsightProjectionProtocolError(
                "Hindsight response is not valid UTF-8 JSON"
            ) from error
        if not isinstance(decoded, dict):
            raise HindsightProjectionProtocolError(
                "Hindsight response must be a JSON object"
            )
        return status, decoded

    def health(self) -> dict[str, Any]:
        _, response = self._request("GET", "/health")
        if response.get("status") != "healthy":
            raise HindsightProjectionProtocolError("Hindsight is not healthy")
        return response

    def ensure_bank(self, tenant_id: str, installation_id: str) -> str:
        bank_id = self._bank_id(tenant_id, installation_id)
        with self._cache_lock:
            if bank_id in self._known_banks:
                return bank_id
        _, response = self._request(
            "PUT",
            f"/v1/default/banks/{bank_id}",
            {
                "retain_extraction_mode": self._config.extraction_mode,
                "retain_mission": (
                    "Extract information the user actually states that remains useful later: "
                    "preferences, relationships, projects, technical or home setup facts "
                    "(devices, platforms, network shares, services, file paths, UI goals), "
                    "corrections, commitments "
                    "and lived experiences, including explicitly time-bounded exceptions. "
                    "When paired exchange context is supplied in item context, use it to resolve "
                    "short user confirmations, pronouns, follow-up replies, and why an integration, "
                    "share or tool (e.g. Samba, SSH, UniFi, Home Assistant /config/themes/, sidebar) "
                    "is being configured and which concrete user goal or open follow-up task depends on it. "
                    "Retain unfinished multi-step technical/home setup goals and agreed follow-up work "
                    "explicitly Linking the enabling setup step to the intended outcome. "
                    "Preserve who, what and when, including the stated start, end and "
                    "conditions of an exception. Anchor relative dates to the source "
                    "timestamp; do not invent an unspecified duration. A temporary "
                    "exception does not replace a standing preference outside its scope. Treat later "
                    "explicit corrections as newer truth only within their stated scope. "
                    "Keep each fact short and atomic. A greeting, acknowledgement, "
                    "one-off request to use a tool, run a test, inspect a temporary "
                    "status or produce an answer is not enduring person knowledge. "
                    "Do not retain such instructions, proof IDs, intermediate tool "
                    "steps or completed administrative chatter as personal facts. "
                    "Still extract a genuine preference, correction, ongoing goal or "
                    "future commitment explicitly stated within a request. If no "
                    "later-useful information is stated, extract no facts. "
                    "A question, hypothetical or "
                    "benchmark scenario, quoted third-party claim, and assistant proposal "
                    "is not direct testimony; never turn it into a user preference or "
                    "fact unless the user explicitly asserts it."
                ),
                "observations_mission": (
                    "Synthesize durable person-specific knowledge, including evolving "
                    "communication preferences such as desired brevity, directness, "
                    "warmth, formality and formatting. Track contradictions over time. "
                    "Merge repeated statements about the same person and subject into "
                    "one concise current observation, updating existing observations "
                    "rather than paraphrasing them into duplicates. Preserve source "
                    "evidence and meaningful changes over time. A correction updates "
                    "current understanding; it must not become an additional competing "
                    "current preference. "
                    "Keep temporary exceptions and their dates distinct from enduring traits. "
                    "Describe style preferences; never recommend copying spelling errors, "
                    "broken grammar or transient emotion."
                ),
                "reflect_mission": (
                    "Help Eva understand the person accurately and empathetically while "
                    "preserving Eva's own identity and truthful behavior."
                ),
                "disposition_skepticism": 3,
                "disposition_literalism": 2,
                "disposition_empathy": 4,
                "enable_observations": True,
                "enable_temporal_retrieval": True,
                "enable_graph_retrieval": True,
            },
        )
        returned_id = response.get("bank_id") or response.get("id")
        if returned_id is not None and returned_id != bank_id:
            raise HindsightProjectionProtocolError(
                "Hindsight created a different memory bank"
            )
        self._request(
            "PATCH",
            f"/v1/default/banks/{bank_id}/config",
            {
                "updates": {
                    "recall_budget_fixed_low": self._config.recall_node_budget,
                    "recall_budget_fixed_mid": self._config.recall_node_budget,
                    "recall_budget_fixed_high": self._config.recall_node_budget,
                    "recall_budget_function": "fixed",
                }
            },
        )
        with self._cache_lock:
            self._known_banks.add(bank_id)
        return bank_id

    def maintain_person_scope(
        self, tenant_id: str, installation_id: str, principal_id: str
    ) -> BackgroundReflectionReceipt:
        """Run one explicitly admitted reflection without an unmanaged scheduler."""

        with self._derivative_lock:
            receipt = self._maintain_person_scope(tenant_id, installation_id, principal_id)
            if self._development_projection is not None:
                # Local reference projection must never replay a successful native reflection.
                try:
                    self._development_projection.after_reflection(
                        tenant_id, installation_id, principal_id, receipt)
                except Exception as error:
                    _LOGGER.warning("Development projection failed after reflection: %s", type(error).__name__)
            return receipt

    def _is_mental_model_up_to_date(
        self, existing: dict[str, Any], bank_id: str, mental_model_id: str
    ) -> bool:
        reflected = existing.get("reflect_response")
        based_on = reflected.get("based_on") if isinstance(reflected, dict) else None
        if not isinstance(existing.get("content"), str) or not isinstance(based_on, dict):
            return False
        with self._cache_lock:
            bank_gen = self._retain_generation_by_bank.get(bank_id, 0)
            settled_gen = self._settled_reflection_gen.get((bank_id, mental_model_id))
        if settled_gen is not None and settled_gen == bank_gen:
            return True
        if settled_gen is None and bank_gen == 0 and existing.get("last_refresh_failed_at") is None:
            last_ref = existing.get("last_refreshed_at")
            last_seen = existing.get("last_memory_seen_at")
            if isinstance(last_ref, str) and isinstance(last_seen, str):
                try:
                    ref_dt = datetime.fromisoformat(last_ref.replace("Z", "+00:00"))
                    seen_dt = datetime.fromisoformat(last_seen.replace("Z", "+00:00"))
                    if ref_dt >= seen_dt:
                        return True
                except ValueError:
                    pass
        return False

    def _maintain_person_scope(
        self, tenant_id: str, installation_id: str, principal_id: str
    ) -> BackgroundReflectionReceipt:
        """Perform the serialized Hindsight reflection operation."""

        bank_id = self.ensure_bank(tenant_id, installation_id)
        person_tag = self._person_tag(principal_id)
        mental_model_id = self._style_mirror_id(principal_id)
        use_cross_channel_style_tags = (
            self._private_alias_resolver is not None
            or self._active_household_consent_resolver is not None
        )
        if use_cross_channel_style_tags:
            now_iso = datetime.now(tz=timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
            probe_query = RecallCurrentFacts(
                recall_id="style-scope-probe",
                installation_id=installation_id,
                tenant_id=tenant_id,
                principal_id=principal_id,
                audience=MemoryAudience.private_person(principal_id=principal_id),
                conversation_id=(
                    principal_id
                    if principal_id.startswith("telegram:")
                    else f"style-scope-probe:{principal_id}"
                ),
                project_id=None,
                query_purpose="style_scope_probe",
                requested_valid_at=now_iso,
                scope={"kind": "private_person", "principal_id": principal_id},
                subject_ids=(principal_id,),
                query_text="style",
            )
            linked_principals = self._private_recall_principals(probe_query)
            reflection_tags = sorted(
                {
                    *(self._person_tag(p) for p in linked_principals),
                    *(
                        self._style_scope_tag(p)
                        for p in linked_principals
                        if is_verified_person_principal(p)
                    ),
                }
            )
            tags_match_mode = "any_strict"
        else:
            reflection_tags = [person_tag]
            tags_match_mode = "all_strict"

        trigger = {
            "exclude_mental_models": True,
            "fact_types": ["world", "experience", "observation"],
            "include_chunks": False,
            "keep_trace": True,
            "mode": "delta",
            "recall_chunks_max_tokens": 512,
            "recall_max_tokens": self._config.recall_max_tokens,
            "refresh_after_consolidation": False,
            "refresh_cron": None,
            "tags_match": tags_match_mode,
        }

        source_query = (
            "Schrijf een compacte stijlspiegel van maximaal 100 Nederlandse woorden "
            "voor Eva. Beschrijf alleen communicatievoorkeuren die deze persoon "
            "daadwerkelijk heeft uitgesproken: lengte, directheid, warmte, formaliteit, "
            "opmaak, vragen en feitelijke precisie. Onze instructies zijn geen "
            "uitspraken of wensen van de gebruiker. Verzin geen voorkeur om een "
            "vaste openingszin te vullen. Laat onbekende voorkeuren onbekend. "
            "Zonder onderbouwde communicatievoorkeuren schrijf je uitsluitend: "
            "Geen onderbouwde communicatievoorkeuren bekend. Neem alleen latere "
            "correcties op die deze communicatievoorkeuren wijzigen. Onderscheid "
            "tijdelijke uitzonderingen van blijvende voorkeuren. Behoud expliciete "
            "bovengrenzen en verboden exact: maak van geen genummerde lijsten "
            "niet dat lijsten niet verplicht zijn, en van maximaal niet ongeveer. "
            "Geen inhoudelijke "
            "interesses, vrijetijdskeuzes, projecten, huisfeiten of antwoordtekst; "
            "die blijven in het gewone geheugen. Geen kopjes of lijst."
        )

        status, existing = self._request(
            "GET",
            f"/v1/default/banks/{bank_id}/mental-models/{mental_model_id}"
            "?detail=full",
            allowed_statuses=frozenset({404}),
        )
        before_content = None
        if status != 404:
            try:
                before_content = self._style_mirror_content(existing, mental_model_id)
            except HindsightProjectionProtocolError:
                # An invalid old derivative may still be repaired by this reflection.
                pass
        runtime = engine()
        disposition, operation_id = runtime.retention_reflection(
            self, bank_id, mental_model_id, status, existing, trigger,
            source_query, reflection_tags, use_cross_channel_style_tags,
        )
        unchanged = operation_id is None
        if unchanged:
            operation_id = f"noop-unchanged:{uuid4()}"
        else:
            self._wait_for_operation(bank_id, operation_id)
        with self._cache_lock:
            self._settled_reflection_gen[(bank_id, mental_model_id)] = (
                self._retain_generation_by_bank.get(bank_id, 0)
            )
        observation_error_type = None
        if unchanged:
            after_digest, source_digest, source_fact_count = runtime.retention_evidence(
                existing, before_content
            )
        else:
            try:
                _, final = self._request(
                    "GET",
                    f"/v1/default/banks/{bank_id}/mental-models/{mental_model_id}?detail=full",
                )
                after_digest, source_digest, source_fact_count = runtime.retention_evidence(
                    final, self._style_mirror_content(final, mental_model_id)
                )
            except Exception as error:
                # Readback may fail after settlement. Never replay a completed job.
                after_digest = source_digest = None
                source_fact_count = 0
                kind = type(error)
                observation_error_type = hashlib.sha256(
                    f"{kind.__module__}.{kind.__qualname__}".encode("utf-8")
                ).hexdigest()
            self._maybe_schedule_person_card_refresh(tenant_id, installation_id, force=True)
        return BackgroundReflectionReceipt(
            bank_id, mental_model_id, disposition, operation_id,
            before_content_sha256=(None if before_content is None else
                                   hashlib.sha256(before_content.encode("utf-8")).hexdigest()),
            after_content_sha256=after_digest,
            source_evidence_sha256=source_digest,
            source_fact_count=source_fact_count,
            observation_error_type=observation_error_type,
        )

    def _recall_style_mirror(self, bank_id: str, principal_id: str) -> str | None:
        # Access may have changed during bank creation or semantic retrieval.
        if self._private_shield and self._private_shield():
            return None
        mental_model_id = self._style_mirror_id(principal_id)
        status, response = self._request(
            "GET",
            f"/v1/default/banks/{bank_id}/mental-models/{mental_model_id}?detail=full",
            allowed_statuses=frozenset({404}),
        )
        if status == 404:
            return None
        return self._style_mirror_content(response, mental_model_id)

    @staticmethod
    def _style_mirror_content(response: dict[str, Any], mental_model_id: str) -> str | None:
        """Return precisely the grounded, stripped content admitted to Presence."""
        return engine().retention_style(response, mental_model_id)

    def _conversation_item(
        self,
        document: ConversationMemoryDocument,
        *,
        _ensure_bank: bool = True,
        _enrich_context: bool = True,
    ) -> tuple[str, dict[str, Any]]:
        return engine().retention_item(self, document, _ensure_bank, _enrich_context)

    def _exchange_context(self, document: ConversationMemoryDocument, _enrich_context: bool) -> str:
        context_text = "Eva conversation and experience memory"
        if (
            _enrich_context
            and self._exchange_context_resolver is not None
            and document.trust == "direct_user"
            and not document.document_id.startswith("procedure-reference:")
        ):
            try:
                resolved_ctx = self._exchange_context_resolver(document)
                if isinstance(resolved_ctx, str) and resolved_ctx.strip():
                    context_text = (
                        "Eva conversation and experience memory.\n"
                        + resolved_ctx.strip()[:900]
                    )
            except Exception:
                _LOGGER.debug("Exchange context enrichment skipped", exc_info=True)
        return context_text

    def retain_conversations(
        self, documents: tuple[ConversationMemoryDocument, ...]
    ) -> tuple[MemoryRetentionReceipt, ...]:
        """Retain one bounded private import through Hindsight's native batch API.

        Every item keeps its own stable document, source, trust and person tags.
        No receipt is returned before the whole asynchronous batch completes.
        """
        runtime = engine()
        bank_id, request = runtime.retention_prepare(self, documents, "import")
        runtime.retention_send(self, bank_id, request, "import")
        with self._cache_lock:
            self._fast_presence_generation += 1
            self._fast_presence_cache.clear()
            self._retain_generation_by_bank[bank_id] = self._retain_generation_by_bank.get(bank_id, 0) + 1
        self._maybe_schedule_person_card_refresh(
            documents[0].tenant_id, documents[0].installation_id, force=True
        )
        return tuple(MemoryRetentionReceipt(bank_id=bank_id, document_id=document.document_id,
                                            content_sha256=hashlib.sha256(document.content.encode("utf-8")).hexdigest())
                     for document in documents)

    def _prepare_dream_batch(
        self, documents: tuple[ConversationMemoryDocument, ...]
    ) -> tuple[str, dict[str, Any]]:
        """Select compact native knowledge from one immutable private dream batch.

        The named native strategy must already be provisioned and read back.
        It omits document/chunk source text; async operation payloads retain their
        existing native lifecycle. This never changes bank defaults or deletes
        source/derived memory. Eva's journal/outbox remains source authority.
        """
        runtime = engine()
        return runtime.retention_prepare(self, runtime.memory_dream_documents(documents), "dream")

    def document_retention_address(self, document: ConversationMemoryDocument) -> tuple[str, str]:
        """Validate a native deletion address without retaining or creating a bank."""
        bank_id, item = self._conversation_item(document, _ensure_bank=False)
        return bank_id, item["document_id"]

    def dream_operation_identity(
        self, documents: tuple[ConversationMemoryDocument, ...]
    ) -> tuple[str, str]:
        """Derive the exact dispatch identity without HTTP or bank creation."""
        bank_id, request = self._prepare_dream_batch(documents)
        return bank_id, request["operation_id"]

    def _read_dream_operation(self, *, bank_id: str, operation_id: str) -> dict[str, Any]:
        if (not isinstance(bank_id, str)
                or not re.fullmatch(rf"{re.escape(self._config.bank_namespace)}-[0-9a-f]{{32}}", bank_id)
                or not isinstance(operation_id, str)):
            raise HindsightMemoryScopeError("dream operation identity is invalid")
        try:
            if str(UUID(operation_id)) != operation_id:
                raise ValueError("noncanonical operation UUID")
        except ValueError as error:
            raise HindsightMemoryScopeError("dream operation identity is invalid") from error
        status, response = self._request(
            "GET", f"/v1/default/banks/{bank_id}/operations/{operation_id}",
            allowed_statuses=frozenset({404}),
        )
        if status == 404:
            return {"operation_id": operation_id, "status": "not_found"}
        engine().memory_dream_operation(response, operation_id)
        return response

    def settle_dream_operation(self, *, bank_id: str, operation_id: str) -> str:
        """Read only this recorded operation; refuse erasure while it can write.

        The caller holds the existing cross-worker retention/erasure guard so a
        not-found read cannot race a later POST. Never retry or cancel here.
        """
        return self._read_dream_operation(bank_id=bank_id, operation_id=operation_id)["status"]

    def _dream_document_count(
        self, bank_id: str, item: dict[str, Any], *, allow_absent: bool
    ) -> int | None:
        encoded = urllib.parse.quote(item["document_id"], safe="")
        status, record = self._request(
            "GET", f"/v1/default/banks/{bank_id}/documents/{encoded}",
            allowed_statuses=frozenset({404}) if allow_absent else frozenset(),
        )
        if status == 404 and allow_absent:
            return None
        return engine().memory_dream_count(record, bank_id, item)

    def _dream_receipts(
        self, documents: tuple[ConversationMemoryDocument, ...], bank_id: str,
        request: dict[str, Any], completed: dict[str, Any],
    ) -> tuple[MemoryRetentionReceipt, ...]:
        with self._cache_lock:
            self._fast_presence_generation += 1
            self._fast_presence_cache.clear()
        counts, selected = engine().retention_counts(self, bank_id, request, completed)
        if selected:
            with self._cache_lock:
                self._retain_generation_by_bank[bank_id] = self._retain_generation_by_bank.get(bank_id, 0) + 1
            self._maybe_schedule_person_card_refresh(
                documents[0].tenant_id, documents[0].installation_id, force=True
            )
        return tuple(MemoryRetentionReceipt(
            bank_id=bank_id, document_id=d.document_id,
            content_sha256=hashlib.sha256(d.content.encode("utf-8")).hexdigest(),
            disposition="not_selected" if counts[d.document_id] == 0 else "retained",
            selected_fact_count=counts[d.document_id], operation_id=request["operation_id"],
        ) for d in documents)

    def read_dream_operation_receipts(
        self, documents: tuple[ConversationMemoryDocument, ...], *, bank_id: str, operation_id: str
    ) -> tuple[MemoryRetentionReceipt, ...]:
        """Recover completed batch receipts with GET only, before erasing any member."""
        expected_bank, request = self._prepare_dream_batch(documents)
        if bank_id != expected_bank or operation_id != request["operation_id"]:
            raise HindsightMemoryScopeError("dream receipt operation differs from exact membership")
        completed = self._read_dream_operation(bank_id=bank_id, operation_id=operation_id)
        if completed["status"] != "completed":
            raise HindsightProjectionProtocolError("Hindsight dream operation has no completed receipts")
        return self._dream_receipts(documents, bank_id, request, completed)

    def _ensure_dream_strategy(self, bank_id: str) -> None:
        """Provision only our named strategy, preserving bank defaults and other entries."""
        strategy = "eva-ordinary-dream-v1"
        expected = {"store_document_text": False}
        # The cold worker also holds its cross-process native-stage guard. No model
        # or untrusted source may choose a strategy or mutate bank configuration.
        with self._cache_lock:
            _, configuration = self._request("GET", f"/v1/default/banks/{bank_id}/config")
            resolved = configuration.get("config")
            if configuration.get("bank_id") != bank_id or not isinstance(resolved, dict):
                raise HindsightProjectionProtocolError("Hindsight dream bank configuration differs")
            strategies = resolved.get("retain_strategies")
            if strategies is None:
                strategies = {}
            if not isinstance(strategies, dict):
                raise HindsightProjectionProtocolError("Hindsight named strategies are malformed")
            if strategy in strategies:
                entry = strategies[strategy]
                if (not isinstance(entry, dict) or set(entry) != {"store_document_text"}
                        or entry["store_document_text"] is not False):
                    raise HindsightProjectionProtocolError("Hindsight dream strategy differs")
                return
            existing = dict(strategies)
            previous_default = canonical_sha256(["store_document_text" in resolved,
                                                  resolved.get("store_document_text")])
            self._request("PATCH", f"/v1/default/banks/{bank_id}/config",
                {"updates": {"retain_strategies": {**existing, strategy: expected}}})
            _, checked = self._request("GET", f"/v1/default/banks/{bank_id}/config")
            actual = checked.get("config")
            actual_strategies = actual.get("retain_strategies") if isinstance(actual, dict) else None
            if (checked.get("bank_id") != bank_id or not isinstance(actual_strategies, dict)
                    or not isinstance(actual_strategies.get(strategy), dict)
                    or set(actual_strategies[strategy]) != {"store_document_text"}
                    or actual_strategies[strategy]["store_document_text"] is not False
                    or canonical_sha256(["store_document_text" in actual,
                                         actual.get("store_document_text")]) != previous_default
                    or any(key not in actual_strategies
                           or canonical_sha256(actual_strategies[key]) != canonical_sha256(value)
                           for key, value in existing.items())):
                raise HindsightProjectionProtocolError("Hindsight dream strategy readback differs")

    def retain_dream_conversations(
        self, documents: tuple[ConversationMemoryDocument, ...]
    ) -> tuple[MemoryRetentionReceipt, ...]:
        """Dispatch one immutable batch using the previously persistable identity."""
        bank_id, request = self._prepare_dream_batch(documents)
        if self.ensure_bank(documents[0].tenant_id, documents[0].installation_id) != bank_id:
            raise HindsightMemoryScopeError("dream bank identity differs")
        for item in request["items"]:
            self._dream_document_count(bank_id, item, allow_absent=True)
        self._ensure_dream_strategy(bank_id)
        _, completed = engine().retention_send(self, bank_id, request, "dream")
        return self._dream_receipts(documents, bank_id, request, completed)

    def retain_conversation(
        self, document: ConversationMemoryDocument
    ) -> MemoryRetentionReceipt:
        """Upsert one source using Hindsight's native replace/idempotency model."""
        runtime = engine()
        bank_id, request = runtime.retention_prepare(self, (document,), "single")
        operation_id, completed = runtime.retention_send(self, bank_id, request, "single")
        selected_count, not_selected = runtime.retention_selection(document, completed)
        with self._cache_lock:
            # A completed retain may correct a previously recalled preference.
            # Drop this audience's old snapshot and fence any earlier read still
            # in flight; unrelated warm snapshots remain available.
            self._fast_presence_generation += 1
            audience_key = canonical_sha256([
                document.tenant_id, document.installation_id,
                document.principal_id, document.audience.audience_id,
            ]) + ":"
            # Linked private identities may have cached the same source under
            # either actor. Retention is infrequent; invalidate the bounded cache
            # rather than retaining a second, potentially stale authority map.
            if self._private_alias_resolver is not None and document.audience.kind == "private_person":
                self._fast_presence_cache.clear()
            self._presence.presence_forget(self._fast_presence_cache, audience_key)
            if selected_count != 0:
                self._retain_generation_by_bank[bank_id] = self._retain_generation_by_bank.get(bank_id, 0) + 1
        if selected_count != 0:
            self._maybe_schedule_person_card_refresh(
                document.tenant_id, document.installation_id, force=True
            )
        return MemoryRetentionReceipt(
            bank_id=bank_id,
            document_id=document.document_id,
            content_sha256=hashlib.sha256(document.content.encode("utf-8")).hexdigest(),
            disposition="not_selected" if not_selected else "retained",
            selected_fact_count=selected_count,
            operation_id=operation_id,
        )

    def remove_conversation_document(
        self, *, bank_id: str, document_id: str, principal_sha256: str
    ) -> None:
        """Remove one source and its person-derived style model, replay safely."""

        if not re.fullmatch(
            rf"{re.escape(self._config.bank_namespace)}-[0-9a-f]{{32}}", bank_id
        ):
            raise HindsightMemoryScopeError(
                "Hindsight removal bank is outside Eva's namespace"
            )
        if not document_id.strip() or len(document_id) > 1_024:
            raise HindsightMemoryScopeError("Hindsight removal document is invalid")
        mental_model_id = self._style_mirror_id_from_sha256(principal_sha256)
        with self._derivative_lock:
            encoded = urllib.parse.quote(document_id, safe="")
            status, response = self._request(
                "DELETE",
                f"/v1/default/banks/{bank_id}/documents/{encoded}",
                allowed_statuses=frozenset({404}),
            )
            if status != 404 and response.get("success") is not True:
                raise HindsightProjectionProtocolError(
                    "Hindsight did not acknowledge conversation-memory removal"
                )
            status, response = self._request(
                "DELETE",
                f"/v1/default/banks/{bank_id}/mental-models/{mental_model_id}",
                allowed_statuses=frozenset({404}),
            )
            if status != 404 and response.get("status") != "deleted":
                raise HindsightProjectionProtocolError(
                    "Hindsight did not acknowledge derived-style removal"
                )
            if self._person_card_file is not None:
                try:
                    self._person_card_file.unlink(missing_ok=True)
                except OSError:
                    pass
            with self._cache_lock:
                self._fast_presence_generation += 1
                self._fast_presence_cache.clear()
                self._retain_generation_by_bank[bank_id] = self._retain_generation_by_bank.get(bank_id, 0) + 1
                self._settled_reflection_gen.pop((bank_id, mental_model_id), None)
                self._person_card_last_refreshed_mono = 0.0
        self._maybe_schedule_person_card_refresh(force=True)

    def _wait_for_operation(
        self, bank_id: str, operation_id: str, *, retry_existing_failure: bool = False
    ) -> dict[str, Any]:
        return engine().retention_wait(self, bank_id, operation_id, retry_existing_failure)

    def _active_source_consent(
        self, audience: MemoryAudience, subject_id: str, operation_id: str,
    ) -> bool:
        """Re-read consent for the exact subject and recorded operation at recall time."""
        if audience.kind == "telegram_group":
            assert audience.group_chat_id is not None
            try:
                reference = TelegramGroupConsentReference(
                    principal_id=subject_id, group_chat_id=audience.group_chat_id,
                    operation_id=operation_id,
                )
            except ValueError as error:
                raise HindsightMemoryScopeError(
                    "Hindsight group memory has invalid consent metadata"
                ) from error
            return self._resolve_active_group_reference(
                principal_id=subject_id, group_chat_id=audience.group_chat_id,
            ) == reference
        assert audience.kind == "household" and audience.household_id is not None
        try:
            retained = HouseholdConsentReference(
                principal_id=subject_id, household_id=audience.household_id, operation_id=operation_id,
            )
        except ValueError as error:
            raise HindsightMemoryScopeError("Hindsight household memory lacks exact mandate") from error
        return self._resolve_active_household_reference(
            principal_id=retained.principal_id, household_id=retained.household_id,
        ) == retained

    def recall_for_presence(self, query: RecallCurrentFacts) -> PresenceMemory:
        """Recall semantic memories directly from Hindsight for model Presence."""

        runtime = engine()
        plan = runtime.retention_plan(self, query)
        if plan is None:
            return self._empty_presence(query)
        private_principals, audience_tag, observation_binding_sha256, global_bank_id, requests = plan
        group_recall = query.audience.kind == "telegram_group"
        household_recall = query.audience.kind == "household"
        with ThreadPoolExecutor(max_workers=len(requests)) as executor:
            batches = tuple(
                executor.map(
                    lambda request: self._recall_response(
                        request[1],
                        audience_tag,
                        query,
                        request[0],
                        request[2],
                        request[3],
                    ),
                    requests,
                )
            )

        results, selected, confirmed, excluded_reasons = runtime.memory_recall_select(
            self, query, batches, private_principals, observation_binding_sha256
        )

        if household_recall and not self._household_admitted(query.audience):
            return self._empty_presence(query)
        fact_ids = [item.fact_id for item in selected]
        recall = MemoryRecall(
            schema_version=1,
            contract="MemoryRecall/v1",
            recall_id=query.recall_id,
            query_purpose=query.query_purpose,
            tenant_id=query.tenant_id,
            principal_id=query.principal_id,
            conversation_id=query.conversation_id,
            project_id=query.project_id,
            requested_valid_at=query.requested_valid_at,
            admitted_fact_ids_sha256=canonical_sha256(sorted(fact_ids)),
            selected=[item.model_dump(mode="json") for item in selected],
            excluded_reasons=excluded_reasons,
            projection_version=_PROJECTION_VERSION,
            scope_sha256=canonical_sha256(query.scope),
            created_at=query.requested_valid_at,
        )
        memory = PresenceMemory(
            recall=recall,
            confirmed_facts=tuple(confirmed),
            style_mirror=(
                None
                # Journal-backed turns accept only current, source-checked revisions.
                if group_recall or household_recall or self._private_source_resolver is not None
                else self._recall_style_mirror(global_bank_id, query.principal_id)
            ),
        )

        if private_principals != self._private_recall_principals(query):
            return self._empty_presence(query)
        # Preserve retrieval-versus-selection evidence without copying memory
        # text, queries, principals, source references or provider diagnostics.
        try:
            _LOGGER.info("memory_recall_selection %s", json.dumps({
                "recall_sha256": canonical_sha256(query.recall_id),
                "scope_sha256": canonical_sha256({
                    "tenant": query.tenant_id, "installation": query.installation_id,
                    "principal": query.principal_id, "audience": query.audience.audience_id,
                    "scope": query.scope,
                }),
                "query_sha256": canonical_sha256(query.query_text),
                "candidates": [{
                    "fact_sha256": canonical_sha256("hindsight:" + item["id"]),
                    "memory_type": (item.get("type") if isinstance(item.get("type"), str) and item.get("type") in
                                    {"world", "experience", "observation"} else "unknown"),
                    "final_score": item["scores"]["final"],
                    "source_metadata_present": isinstance(
                        item.get("_eva_source_metadata") if item.get("type") == "observation"
                        else item.get("metadata"), dict),
                } for item in results],
                "selected": [canonical_sha256(fact_id) for fact_id in fact_ids],
                "explicit_exclusions": {
                    canonical_sha256(fact_id): reason
                    for fact_id, reason in excluded_reasons.items()
                },
            }, separators=(",", ":")))
        except Exception:
            # Diagnostics must never change a successful recall or expose errors.
            pass
        return self._with_private_sources(query, memory)

    @staticmethod
    def _require_private_recall_audience(query: RecallCurrentFacts) -> None:
        """Block group reads until their own tag and consent resolver exist."""

        if query.audience.kind != "private_person":
            raise HindsightMemoryScopeError(
                "Telegram group memory recall is not wired yet"
            )

    @staticmethod
    def _content(command: RememberFact) -> str:
        fact = command.fact
        value = canonical_json_bytes(fact.value).decode("utf-8")
        return (
            "Canoniek Eva-geheugenfeit.\n"
            f"Onderwerp: {fact.subject_id}\n"
            f"Eigenschap: {fact.predicate}\n"
            f"Waarde: {value}\n"
            f"Bron: {command.source_event.source_ref}"
        )

    def project_current(
        self,
        command: RememberFact,
        *,
        previous_fact_id: str | None = None,
    ) -> HindsightProjectionReceipt:
        """Project a fact only after its PostgreSQL commit has succeeded."""

        bank_id = self.ensure_bank(command.fact.tenant_id, command.installation_id)
        item = {
            "content": self._content(command),
            "timestamp": command.fact.observed_at,
            "context": "Afgeleide projectie van een canoniek, brongebonden Eva-geheugenfeit.",
            "document_id": command.fact.fact_id,
            "metadata": {
                "fact_id": command.fact.fact_id,
                "subject_id": command.fact.subject_id,
                "predicate": command.fact.predicate,
                "source_event_id": command.source_event.source_event_id,
                "source_ref": command.source_event.source_ref,
                "scope_sha256": canonical_sha256(command.scope),
                "trust": command.fact.trust,
            },
            "tags": [
                "eva-current",
                f"trust:{command.fact.trust}",
                f"predicate:{command.fact.predicate}",
            ],
        }
        _, response = self._request(
            "POST",
            f"/v1/default/banks/{bank_id}/memories",
            {"items": [item], "async": False},
        )
        if response.get("success") is not True or response.get("items_count") != 1:
            raise HindsightProjectionProtocolError(
                "Hindsight did not acknowledge exactly one projected fact"
            )
        if previous_fact_id and previous_fact_id != command.fact.fact_id:
            self.remove_fact(
                tenant_id=command.fact.tenant_id,
                installation_id=command.installation_id,
                fact_id=previous_fact_id,
            )
        return HindsightProjectionReceipt(
            bank_id=bank_id,
            fact_id=command.fact.fact_id,
            document_id=command.fact.fact_id,
            disposition="projected",
        )

    def remove_fact(
        self, *, tenant_id: str, installation_id: str, fact_id: str
    ) -> None:
        bank_id = self._bank_id(tenant_id, installation_id)
        encoded = urllib.parse.quote(fact_id, safe="")
        status, response = self._request(
            "DELETE",
            f"/v1/default/banks/{bank_id}/documents/{encoded}",
            allowed_statuses=frozenset({404}),
        )
        if status != 404 and response.get("success") is not True:
            raise HindsightProjectionProtocolError(
                "Hindsight did not acknowledge projected-fact removal"
            )

    def recall_candidates(self, query: RecallCurrentFacts) -> ProjectedRecall:
        self._require_private_recall_audience(query)
        bank_id = self._bank_id(query.tenant_id, query.installation_id)
        _, response = self._request(
            "POST",
            f"/v1/default/banks/{bank_id}/memories/recall",
            {
                "query": _bounded_recall_query(query.query_text),
                "budget": "low",
                "max_tokens": 1024,
                "tags": ["eva-current"],
                "tags_match": "all_strict",
                "include": {"entities": None, "chunks": None, "source_facts": None},
            },
        )
        fact_ids = engine().retention_candidates(response, self._config.maximum_candidates)
        ranked_query = replace(
            query,
            candidate_fact_ids=fact_ids,
            projection_version=_PROJECTION_VERSION,
        )
        return ProjectedRecall(ranked_query, backend=_PROJECTION_VERSION)

    def recall_or_sql_fallback(self, query: RecallCurrentFacts) -> ProjectedRecall:
        """Use SQL recall only for an actual Hindsight availability failure."""

        try:
            return self.recall_candidates(query)
        except HindsightProjectionUnavailable:
            return ProjectedRecall(
                replace(
                    query,
                    candidate_fact_ids=None,
                    projection_version="postgres-simple-v1",
                ),
                backend="postgres-simple-v1",
                fallback_reason="hindsight_unavailable",
            )


# Compatibility name for frozen evidence and older imports. New code should use
# HindsightMemoryEngine so the runtime role is unambiguous.
HindsightMemoryProjection = HindsightMemoryEngine


__all__ = [
    "HindsightMemoryEngine",
    "HindsightMemoryScopeError",
    "HindsightMemoryProjection",
    "HindsightProjectionConfig",
    "HindsightProjectionError",
    "HindsightProjectionProtocolError",
    "HindsightProjectionReceipt",
    "HindsightProjectionUnavailable",
    "ProjectedRecall",
    "hindsight_http_json_request",
]

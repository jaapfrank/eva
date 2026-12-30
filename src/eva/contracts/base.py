"""Shared, framework-free primitives for Eva's durable contracts.

This package deliberately depends on the Python standard library and Pydantic
only, with an optional native encoder for validated values. Contract
instances are immutable and reject fields that are not part of
their declared wire version.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from datetime import datetime
from importlib import import_module
from types import ModuleType
from typing import Annotated, Any, Literal, TypeAlias

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)


def _native_json() -> ModuleType | None:
    try:
        native = import_module("eva_text_rs")
    except ModuleNotFoundError as exc:
        if exc.name != "eva_text_rs":
            raise
        return None
    if native.INTERFACE_VERSION != 1:
        raise RuntimeError("unsupported eva_text_rs interface")
    if all(hasattr(native, name) for name in ("encode_validated", "model_fits", "permitted_scalars")):
        return native
    return None


_NATIVE_JSON = _native_json()
# The pinned native encoder uses Unicode 15.0. Other interpreters and
# standalone schema tools retain the matching Python reference rules.
_CHECKED_JSON = (_NATIVE_JSON if unicodedata.unidata_version == "15.0.0"
                 and hasattr(_NATIVE_JSON, "valid_json_tree") else None)
CANONICAL_JSON_PROFILE = "EvaCanonicalJSON/v1"
MAX_CONTRACT_BYTES = 1_048_576
MAX_NESTING_DEPTH = 64
MAX_COLLECTION_ITEMS = 1_024
JSON_SAFE_INTEGER_MAX = 9_007_199_254_740_991
RELATIVE_ARTIFACT_PATH_PATTERN = (
    r"^[A-Za-z0-9][A-Za-z0-9._-]*"
    r"(?:/(?:[A-Za-z0-9_-][A-Za-z0-9._-]*"
    r"|\.[A-Za-z0-9_-][A-Za-z0-9._-]*"
    r"|\.\.[A-Za-z0-9._-]+))*$"
)
RELATIVE_ARTIFACT_PATH_LINE_TERMINATOR_PATTERN = r"[\n\r\u2028\u2029]"


# The StringConstraints below already enforce the exact ASCII wire shape.
# Only the calendar and clock values still need to be parsed.
def _timestamp(value: str) -> str:
    try:
        datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("must be canonical UTC YYYY-MM-DDTHH:MM:SSZ") from exc
    return value


def _date(value: str) -> str:
    try:
        datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("must be an ISO 8601 calendar date") from exc
    return value


PositiveInt32 = Annotated[int, Field(ge=1, le=2_147_483_647)]
EffectClass = Literal[
    "read", "effect", "confirmation_delivery_effect", "outcome_delivery_effect",
    "recovery_read", "verification_read", "breaker_probe_read",
]
UsageMeasurement = Literal["measured", "partial", "unmeasured"]
UsageInputTokens = Annotated[int | None, Field(ge=0, le=3_200_000)]
UsageOutputTokens = Annotated[int | None, Field(ge=0, le=1_000_000)]
UsageTotalTokens = Annotated[int | None, Field(ge=0, le=3_300_000)]
UsageCostMicros = Annotated[int | None, Field(ge=0, le=1_000_000_000)]
Identifier: TypeAlias = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=192,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9:._/@+\-=]*$",
    ),
]
ShortText: TypeAlias = Annotated[str, StringConstraints(min_length=1, max_length=512)]
NaturalText: TypeAlias = Annotated[
    str, StringConstraints(min_length=1, max_length=65_536)
]
Sha256: TypeAlias = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
MimeType: TypeAlias = Annotated[
    str,
    StringConstraints(
        min_length=3,
        max_length=127,
        pattern=r"^[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*$",
    ),
]
LanguageTag: TypeAlias = Annotated[
    str,
    StringConstraints(
        min_length=2, max_length=35, pattern=r"^[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*$"
    ),
]
RelativeArtifactPath: TypeAlias = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=512,
        pattern=RELATIVE_ARTIFACT_PATH_PATTERN,
    ),
    Field(
        json_schema_extra={
            "not": {"pattern": RELATIVE_ARTIFACT_PATH_LINE_TERMINATOR_PATTERN}
        }
    ),
]
Timestamp: TypeAlias = Annotated[
    str,
    StringConstraints(
        min_length=20,
        max_length=20,
        pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$",
    ),
    AfterValidator(_timestamp),
]
CalendarDate: TypeAlias = Annotated[
    str,
    StringConstraints(
        min_length=10,
        max_length=10,
        pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
    ),
    AfterValidator(_date),
]
JsonInteger: TypeAlias = Annotated[
    int, Field(ge=-JSON_SAFE_INTEGER_MAX, le=JSON_SAFE_INTEGER_MAX)
]
type JsonScalar = str | JsonInteger | bool | None
type JsonValue = JsonScalar | list[JsonValue] | dict[str, JsonValue]


_FORBIDDEN_UNICODE_RE = re.compile(
    "[\x00\ud800-\udfff\ufdd0-\ufdef"
    + "".join(
        chr((plane << 16) | suffix)
        for plane in range(17)
        for suffix in (0xFFFE, 0xFFFF)
    )
    + "]"
)


def _validate_unicode(value: str) -> None:
    if value.isascii():
        if "\x00" in value:
            raise ValueError("NUL is forbidden")
        return
    if not unicodedata.is_normalized("NFC", value):
        raise ValueError("all strings and object keys must be NFC normalized")
    if _NATIVE_JSON is not None and _NATIVE_JSON.permitted_scalars(value):
        return
    match = _FORBIDDEN_UNICODE_RE.search(value)
    if match is not None:
        codepoint = ord(match.group(0))
        if 0xD800 <= codepoint <= 0xDFFF:
            raise ValueError("surrogate code points are forbidden")
        if codepoint == 0:
            raise ValueError("NUL is forbidden")
        raise ValueError("Unicode noncharacters are forbidden")


def validate_json_value(value: Any, *, depth: int = 0) -> None:
    """Validate the language-neutral subset used by durable JSON fields."""

    if depth == 0 and _CHECKED_JSON is not None and _CHECKED_JSON.valid_json_tree(value):
        return
    if depth > MAX_NESTING_DEPTH:
        raise ValueError("maximum JSON nesting depth exceeded")
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, int):
        if not -JSON_SAFE_INTEGER_MAX <= value <= JSON_SAFE_INTEGER_MAX:
            raise ValueError(
                "JSON integer exceeds the exact I-JSON interoperable range"
            )
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite JSON numbers are forbidden")
        raise ValueError(
            "floating-point JSON numbers are forbidden; use scaled integers"
        )
    if isinstance(value, str):
        _validate_unicode(value)
        return
    if isinstance(value, list):
        if len(value) > MAX_COLLECTION_ITEMS:
            raise ValueError("maximum JSON array length exceeded")
        for item in value:
            validate_json_value(item, depth=depth + 1)
        return
    if isinstance(value, dict):
        if len(value) > MAX_COLLECTION_ITEMS:
            raise ValueError("maximum JSON object size exceeded")
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("JSON object keys must be strings")
            _validate_unicode(key)
            validate_json_value(item, depth=depth + 1)
        return
    raise ValueError(
        f"value of type {type(value).__name__} is not language-neutral JSON"
    )


def validate_usage_counters(
    scope: Literal["delegated work", "workboard"], measurement: UsageMeasurement,
    input_tokens: int | None, output_tokens: int | None, total_tokens: int | None,
    cost_usd_micros: int | None, *activity: int | None,
) -> None:
    """Known zeroes count. A partial measurement may omit the entire token group."""
    values = (input_tokens, output_tokens, total_tokens, cost_usd_micros, *activity)
    missing = values.count(None)
    if measurement == "unmeasured" and missing != len(values):
        raise ValueError(f"unmeasured {scope} usage cannot carry values")
    if measurement == "measured" and missing:
        raise ValueError(f"measured {scope} usage must carry every value")
    if measurement == "partial" and missing == len(values):
        raise ValueError(f"partial {scope} usage must carry a value")
    if input_tokens is None and output_tokens is None and total_tokens is None:
        return
    if input_tokens is None or output_tokens is None or total_tokens is None:
        if scope == "workboard":
            raise ValueError("workboard token counters must stay together")
        raise ValueError("delegated work token counters must be present together")
    if total_tokens != input_tokens + output_tokens:
        if scope == "workboard":
            raise ValueError("workboard token counters differ")
        raise ValueError("delegated work total tokens differ")


def _sorted_json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


class ContractModel(BaseModel):
    """Base for every versioned durable or wire contract."""

    model_config = ConfigDict(
        # Core, worker and wall share these definitions, but use different subsets.
        defer_build=True,
        extra="forbid",
        frozen=True,
        strict=True,
        validate_assignment=True,
        validate_default=True,
        str_strip_whitespace=False,
    )

    @model_validator(mode="before")
    @classmethod
    def _guard_language_neutral_input(cls, value: Any) -> Any:
        validate_json_value(value)
        return value

    @model_validator(mode="after")
    def _guard_direct_construction_size(self) -> "ContractModel":
        payload = self.model_dump(mode="json")
        if _NATIVE_JSON is not None and _NATIVE_JSON.model_fits(
            payload, MAX_CONTRACT_BYTES, MAX_NESTING_DEPTH
        ):
            return self
        if len(_sorted_json_bytes(payload)) > MAX_CONTRACT_BYTES:
            raise ValueError(f"contract exceeds {MAX_CONTRACT_BYTES} UTF-8 bytes")
        return self


class Version1Contract(ContractModel):
    """Required version metadata shared by v1 contracts.

    The content hash is computed over the final canonical contract bytes by the
    enclosing record/evidence authority.  A caller-supplied self-hash would be
    circular and could be mistaken for earned evidence, so it is not a field on
    this base type.
    """

    schema_version: Literal[1]


class Version2Contract(ContractModel):
    """Required version metadata for an additive, non-v1-compatible wire shape."""

    schema_version: Literal[2]


class Version3Contract(ContractModel):
    """Required version metadata for an additive, non-v2-compatible wire shape."""

    schema_version: Literal[3]

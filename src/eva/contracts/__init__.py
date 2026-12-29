"""Strict Eva 2 language-neutral contracts.

Import contract types from their focused modules.  The closed registry and
canonical reader are exported here for wire boundaries and schema generation.
"""

from typing import TYPE_CHECKING

from .base import (
    CANONICAL_JSON_PROFILE,
    JSON_SAFE_INTEGER_MAX,
    MAX_CONTRACT_BYTES,
    ContractModel,
    Version1Contract,
    Version2Contract,
    Version3Contract,
)
from .canonical_json import (
    DuplicateKeyError,
    canonical_json_bytes,
    canonical_sha256,
    contract_reader,
    decode_json_bytes,
    parse_contract_bytes,
    require_canonical_bytes,
)

if TYPE_CHECKING:
    from .registry import CONTRACT_REGISTRY, read_contract_bytes, schema_filename


def __getattr__(name: str):
    # Basic JSON helpers are used throughout Eva. Only wire boundaries need all schemas.
    if name not in {"CONTRACT_REGISTRY", "read_contract_bytes", "schema_filename"}:
        raise AttributeError(name)
    from . import registry
    value = getattr(registry, name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()).union(__all__))


__all__ = [
    "CANONICAL_JSON_PROFILE",
    "CONTRACT_REGISTRY",
    "contract_reader",
    "JSON_SAFE_INTEGER_MAX",
    "MAX_CONTRACT_BYTES",
    "ContractModel",
    "DuplicateKeyError",
    "Version1Contract",
    "Version2Contract",
    "Version3Contract",
    "canonical_json_bytes",
    "canonical_sha256",
    "decode_json_bytes",
    "parse_contract_bytes",
    "read_contract_bytes",
    "require_canonical_bytes",
    "schema_filename",
]

"""Lossless JSON boundary for native Home Assistant receipt verification."""
import json
from decimal import Decimal, InvalidOperation

from eva.adapters.local_tokenizer import native_text
from eva.contracts.canonical_json import _reject_constant, _unique_object


def _ha_json(raw):
    # HA permits decimal settings. Keep booleans distinct from numbers.
    return json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant,
                      parse_int=Decimal, parse_float=Decimal)


def rest_change_verified(receipts) -> bool | None:
    """Only prove supported writes against fresh observations. None leaves other protocols alone."""
    try:
        return native_text().ha_rest_change_verified(receipts, _ha_json, Decimal)
    except (InvalidOperation, ValueError, TypeError, RecursionError):
        return False


def exact_readback_path(args) -> str | None:
    """One local resource, never an address, a selector or a provider response."""
    try:
        return native_text().ha_exact_readback_path(args, _ha_json, Decimal)
    except (InvalidOperation, ValueError, TypeError, RecursionError):
        return None

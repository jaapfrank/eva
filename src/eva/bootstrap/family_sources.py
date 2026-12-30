"""Bind private family context to a current member, source documents and replies."""
import hashlib
import json
import os
from pathlib import Path

from eva.application.household_head_settings import HouseholdHeadSettings
from eva.contracts.canonical_json import canonical_sha256


def _member(runtime, principal, now, turn=None, *, dashboard_day=False):
    """Match the current chat, binding and household record. Never route by display name."""
    root = Path(os.environ["EVA_MODEL_PROVIDER_DIRECTORY"])
    reader = runtime.private_person_memory_sources(principal)
    if turn is not None and not reader._private_channels(turn):
        return None
    owner = str(reader._owner)
    alias = (None if reader._bindings is None else reader._bindings.private_bridge_principal(
        principal_id=owner, principal_binding_id=reader._binding))
    # Only the day view may use the exact authenticated dashboard without a
    # Telegram bridge. Action providers and private delivery still need it.
    if not alias:
        if (not dashboard_day or turn is None or principal != owner or turn.principal_id != owner
                or turn.conversation_id != f"dashboard:{reader._binding}"):
            return None
    elif principal not in (owner, alias):
        return None
    rows = HouseholdHeadSettings(root).status(now=now)["members"]
    matches = [m for m in rows if m.get("status") == "active" and m.get("role") in ("gezin", "gezinshoofd")
               and m.get("principal_id") == owner and m.get("principal_binding_id") == str(reader._binding)
               and (not alias or "telegram:" + str(m.get("telegram_user_id")) == alias)]
    if len(matches) != 1:
        return None
    reader.owner_identity(now=now)
    member = matches[0]
    name = member["display_name"].strip()
    if not name or sum(m.get("display_name", "").strip().casefold() == name.casefold() for m in rows) != 1:
        return None
    return root, owner, name, alias, str(reader._binding), str(member.get("member_id") or "")


def _preferences(member):
    config = os.environ.get("EVA_FAMILY_LIFE_FILE")
    if config:
        profile = json.loads(Path(config).read_bytes())
        if profile.get("principal") == member[1] and profile.get("binding") == member[4]:
            return profile
    return {}


def _source_ids(sources):
    return [canonical_sha256([s["principal_id"], s["document_id"], s["content_sha256"]]) for s in sources]


def exchange_hash(item, reply):
    identity = {key: item[key] for key in ("document_id", "principal_id", "source_ref",
                                          "evidence_ref", "occurred_at", "content_sha256")}
    return canonical_sha256({**identity, "reply_at": reply.generated_at, "reply_sha256": reply.text_sha256})


def _private_snapshot_key():
    from eva.bootstrap.private_followup import guest_present
    if guest_present():
        return None
    path = os.environ.get("EVA_FAMILY_LIFE_FILE")
    return hashlib.sha256(Path(path).read_bytes()).digest() if path else b""

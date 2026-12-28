"""Source-only reflection selection for installations without native support."""
from datetime import datetime
import hashlib
from itertools import groupby
from operator import itemgetter

from eva.application.memory_source_lifecycle import CompactedPrivateMemorySource


def memory_reflection_candidates(store, events, reserved_until, now, recovery):
    from eva.adapters.projection.hindsight import is_verified_person_principal

    people, claims = set(), []
    for thread, rows in groupby(events, key=itemgetter(0)):
        _, kind, data, _ = next(rows)
        if kind != "MEMORY_RETAIN_QUEUED":
            continue
        if not isinstance(data, dict) or data.get("content_erasure"):
            continue
        try:
            document = store._document_from_data(data)
            if (document.tenant_id != store._tenant_id
                    or document.installation_id != store._installation_id
                    or (document.audience.kind != "private_person"
                        and not (document.audience.kind == "household"
                                 and is_verified_person_principal(document.principal_id)))
                    or (document.retention_until is not None and
                        datetime.fromisoformat(document.retention_until.replace("Z", "+00:00")) <= now)):
                continue
        except (RuntimeError, ValueError, TypeError):
            continue
        content_hash = (document.content_compaction.content_sha256
            if isinstance(document, CompactedPrivateMemorySource)
            else hashlib.sha256(document.content.encode("utf-8")).hexdigest())
        latest = None
        matches = False
        for _, kind, data, occurred_at in rows:
            if kind == "MEMORY_REFLECTION_CLAIMED":
                matches = False
                break
            if kind == "MEMORY_RETAIN_SUCCEEDED":
                latest = occurred_at if latest is None else max(latest, occurred_at)
                if not isinstance(data, dict):
                    continue
                matches |= (data.get("document_id") == document.document_id
                            and data.get("content_sha256") == content_hash)
        if not matches or latest is None:
            continue
        if recovery:
            reserved = reserved_until.get(hashlib.sha256(document.principal_id.encode()).hexdigest())
            if reserved is None or reserved < latest:
                people.add(document.principal_id)
        else:
            claims.append((thread, hashlib.sha256(document.document_id.encode()).hexdigest()))
    return sorted(people), claims

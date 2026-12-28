"""One-pass reflection authorization checks over synthetic post-lock events."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from importlib import import_module
from types import SimpleNamespace

import pytest

from eva.adapters.postgres import memory_outbox as outbox
from eva.application.memory_audience import MemoryAudience
from tests.application.test_memory_background import _document


NOW = datetime(2026, 8, 24, 12, 0, tzinfo=UTC)


def _events():
    for index, case in enumerate(("good", "duplicate_person", "reserved", "expired", "erased",
                                  "different_scope", "digest", "claimed", "missing", "malformed", "second")):
        person = "zoe" if case == "second" else "legacy" if case == "reserved" else "anna"
        doc = replace(_document(), document_id=case, principal_id=person,
                      content="Private test Ω " * 120,
                      audience=MemoryAudience.private_person(principal_id=person))
        data = outbox.PostgresMemoryOutbox._document_data(doc)
        if case == "expired":
            data["retention_until"] = NOW.isoformat()
        if case == "erased":
            data["content_erasure"] = {"status": "erased"}
        if case == "different_scope":
            data["installation_id"] = "elsewhere"
        if case == "malformed":
            data.pop("principal_id")
        key = f"thread-{index:02}"
        yield key, "MEMORY_RETAIN_QUEUED", data, NOW
        if case != "missing":
            receipt = {"document_id": doc.document_id,
                       "content_sha256": "0"*64 if case == "digest" else sha256(doc.content.encode()).hexdigest()}
            yield key, "MEMORY_RETAIN_SUCCEEDED", receipt, NOW
        if case == "claimed":
            yield key, "MEMORY_REFLECTION_CLAIMED", {}, NOW + timedelta(seconds=1)


@pytest.mark.parametrize("recovery", [False, True])
def test_receipt_identity_legacy_reservations_and_claim_fence(recovery):
    document = _document()
    store = SimpleNamespace(_tenant_id=document.tenant_id, _installation_id=document.installation_id,
                            _document_from_data=outbox.conversation_memory_document_from_outbox_data)
    reserved = {sha256(b"legacy").hexdigest(): NOW}
    native = import_module("eva_text_rs")
    assert native.MEMORY_SELECTION_VERSION == 1
    actual = native.memory_reflection_candidates(store, _events(), reserved, NOW, recovery)
    if recovery:
        assert actual == (["anna", "zoe"], [])
    else:
        claimed = [(f"thread-{index:02}", sha256(doc_id.encode()).hexdigest())
                   for index, doc_id in ((0, "good"), (1, "duplicate_person"), (2, "reserved"), (10, "second"))]
        assert actual == ([], claimed)


def test_reflection_fails_before_sql_with_outdated_selection(monkeypatch):
    stale = SimpleNamespace(INTERFACE_VERSION=1, MEMORY_SELECTION_VERSION=0)
    monkeypatch.setattr(outbox, "import_module", lambda _: stale)
    with pytest.raises(ImportError, match="Incompatible Eva reflection selection"):
        object.__new__(outbox.PostgresMemoryOutbox)._reflection_candidates(None, now=NOW)

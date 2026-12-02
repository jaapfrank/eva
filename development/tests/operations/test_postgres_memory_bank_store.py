"""Unit and route tests for native PostgresMemoryBankStore (#74)."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient
import sqlalchemy as sa

from eva.adapters.postgres.memory_bank_store import (
    PostgresMemoryBankStore,
    install_memory_bank_routes,
    is_postgres_memory_url,
)
from eva.adapters.projection.hindsight import (
    HindsightMemoryEngine,
    HindsightProjectionConfig,
)


def _sqlite_store() -> PostgresMemoryBankStore:
    engine = sa.create_engine(
        "sqlite://",
        future=True,
        connect_args={"check_same_thread": False},
        poolclass=sa.pool.StaticPool,
    )
    return PostgresMemoryBankStore(engine)


def test_is_postgres_memory_url_detects_core_and_postgres_schemes() -> None:
    assert is_postgres_memory_url("http://127.0.0.1:44710") is True
    assert is_postgres_memory_url("http://localhost:44710") is True
    assert is_postgres_memory_url("postgres://local") is True
    assert is_postgres_memory_url("http://127.0.0.1:44672") is False


def test_retain_recall_strict_tags_and_document_lifecycle() -> None:
    store = _sqlite_store()
    status, health = store.dispatch_request("GET", "/health")
    assert status == 200 and health["status"] == "healthy" and health["backend"] == "postgres"

    status, bank = store.dispatch_request("PUT", "/v1/default/banks/bank-nl", {"mission": "Helpen"})
    assert status == 200 and bank["bank_id"] == "bank-nl"

    status, retained = store.dispatch_request(
        "POST",
        "/v1/default/banks/bank-nl/memories",
        {
            "async": True,
            "operation_id": "11111111-1111-1111-1111-111111111111",
            "items": [
                {
                    "document_id": "doc-1",
                    "content": "Jaap drinkt graag sterke espresso in de ochtend.",
                    "tags": ["eva-person-a", "direct"],
                    "metadata": {"source_ref": "msg-1"},
                },
                {
                    "document_id": "doc-2",
                    "content": "De zolderlamp gebruikt Zigbee via Home Assistant.",
                    "tags": ["eva-person-b"],
                    "metadata": {"source_ref": "msg-2"},
                },
            ],
        },
    )
    assert status == 200 and retained["success"] is True and retained["items_count"] == 2

    status, op = store.dispatch_request(
        "GET", "/v1/default/banks/bank-nl/operations/11111111-1111-1111-1111-111111111111"
    )
    assert status == 200 and op["status"] == "completed"
    assert op["result_metadata"]["unit_ids_count"] == 2

    # Strict tag isolation: person-a never sees person-b facts
    status, recalled = store.dispatch_request(
        "POST",
        "/v1/default/banks/bank-nl/memories/recall",
        {
            "query": "espresso koffie",
            "tags": ["eva-person-a"],
            "tags_match": "all_strict",
        },
    )
    assert status == 200
    assert len(recalled["results"]) == 1
    assert "espresso" in recalled["results"][0]["text"]

    # Document read + delete
    status, doc = store.dispatch_request("GET", "/v1/default/banks/bank-nl/documents/doc-1")
    assert status == 200 and doc["memory_unit_count"] == 1
    status, deleted = store.dispatch_request("DELETE", "/v1/default/banks/bank-nl/documents/doc-1")
    assert status == 200 and deleted["deleted"] == 1
    status, missing = store.dispatch_request("GET", "/v1/default/banks/bank-nl/documents/doc-1")
    assert status == 404


def test_hindsight_engine_uses_in_process_postgres_store_without_http() -> None:
    store = _sqlite_store()
    engine = HindsightMemoryEngine(
        HindsightProjectionConfig("http://127.0.0.1:44710"),
        local_bank_store=store,
    )
    assert engine.health()["status"] == "healthy"
    bank_id = engine.ensure_bank("tenant-1", "install-1")
    assert bank_id.startswith("eva2-")


def test_fastapi_routes_serve_hindsight_compatible_endpoints() -> None:
    store = _sqlite_store()
    app = FastAPI()
    install_memory_bank_routes(app, store)
    client = TestClient(app)

    assert client.get("/health").json()["status"] == "healthy"
    put_resp = client.put("/v1/default/banks/eva-gezins-kennisbank", json={"name": "Gezin"})
    assert put_resp.status_code == 200
    post_resp = client.post(
        "/v1/default/banks/eva-gezins-kennisbank/memories",
        json={"items": [{"document_id": "kb-1", "content": "Wifi wachtwoord staat in de meterkast."}]},
    )
    assert post_resp.status_code == 200
    recall_resp = client.post(
        "/v1/default/banks/eva-gezins-kennisbank/memories/recall",
        json={"query": "meterkast wifi"},
    )
    assert recall_resp.status_code == 200
    assert "meterkast" in recall_resp.json()["results"][0]["text"]

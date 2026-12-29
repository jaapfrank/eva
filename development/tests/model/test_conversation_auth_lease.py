from __future__ import annotations

import json
from pathlib import Path

import pytest

from eva.adapters.model.contracts import ConversationModelError
from eva.adapters.model.pydantic_conversation import PydanticConversationModel


def test_conversation_loads_only_the_expected_shared_lease_contract(
    monkeypatch,
) -> None:
    observed: dict[str, object] = {}

    def read_lease(path: str, **kwargs: object) -> bytes:
        observed["path"] = path
        observed.update(kwargs)
        return json.dumps(
            {
                "access_token": "access-token",
                "account_id": "account-id",
                "contract": "EvaModelAccessLease/v1",
                "source_sha256": "a" * 64,
            }
        ).encode("utf-8")

    monkeypatch.setattr(
        "eva.adapters.model.pydantic_conversation.read_shared_runtime_file_bytes",
        read_lease,
    )
    model = PydanticConversationModel(auth_file=Path("/run/eva/model-lease/auth.json"))

    assert model._load_auth() == ("access-token", "account-id")
    assert observed == {
        "path": "/run/eva/model-lease/auth.json",
        "setting_name": "conversation auth lease",
        "owner_uid": 1000,
        "reader_gid": 65532,
        "required_mode": 0o640,
    }


@pytest.mark.parametrize("change", [
    {"extra": True}, {"contract": "other"}, {"source_sha256": "a" * 63},
    {"access_token": None}, {"account_id": ""},
])
def test_both_model_paths_reject_malformed_leases(monkeypatch, change):
    from eva.bootstrap import delegated_work_provider as worker

    path = Path("/unused/synthetic")
    raw = json.dumps({"access_token": "fixture", "account_id": "fixture",
                      "contract": "EvaModelAccessLease/v1", "source_sha256": "a" * 64, **change}).encode()
    monkeypatch.setattr("eva.adapters.model.pydantic_conversation.read_shared_runtime_file_bytes",
                        lambda *args, **kwargs: raw)
    monkeypatch.setattr(worker, "read_shared_runtime_file_bytes", lambda *args, **kwargs: raw)
    with pytest.raises(ConversationModelError, match="conversation"):
        PydanticConversationModel(auth_file=path)._load_auth()
    with pytest.raises(RuntimeError, match="delegated child model"):
        worker.validate_delegated_model_access_lease(path)

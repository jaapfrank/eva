"""An archived document layout cannot grant write access to the restored target."""
import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.contracts.canonical_json import canonical_sha256
from eva.operations import portable_restore_authority, restore_activation as restore


@pytest.mark.parametrize("change", ["omitted", "stale", "target", "unverified", "complete"])
def test_verify_relocated_documents_before_releasing_hold(change, monkeypatch):
    db = Mock()
    db.in_nested_transaction.return_value = False
    identity = {"tenant_id": "new-tenant", "installation_id": "new-install"}
    components = {"memory": {}, "gateway": {}, "documents": {"providers": ["saved-documents"]}}
    package = json.dumps({
        "source_tenant_id": "old-tenant", "source_installation_id": "source",
        "source_components": components, "runtime_identity": identity,
    }).encode()
    archive_hash = hashlib.sha256(package).hexdigest()
    db.execute.return_value.mappings.return_value.one_or_none.return_value = {
        "restore_id": "r", "held": True, "same_database": True, "target_database_oid": 12,
        "archive_sha256": archive_hash, "tenant_id": "old-tenant", "installation_id": "source",
        "runtime_tenant_id": identity["tenant_id"], "runtime_installation_id": identity["installation_id"],
    }
    db.execute.return_value.rowcount = 1
    grant = SimpleNamespace(authority_sha256="b" * 64)
    monkeypatch.setattr(portable_restore_authority, "authorize_installation_recovery",
                        Mock(return_value=(grant, None)))
    close = Mock(return_value=0)
    monkeypatch.setattr(restore, "close_restored_voice_sessions", close)
    requirements = list(restore._RELEASE_REQUIREMENTS)
    assert "native_document_artifacts_and_journals_require_separate_verified_relocation" in requirements
    verified = {k: canonical_sha256(v) for k, v in components.items()}
    receipt = {
        "contract": "EvaRestoreActivationComponents/v1", "restore_id": "r",
        "archive_sha256": archive_hash, "target_database_oid": 12,
        "verified_requirements": requirements.copy(), "verified_components": verified,
    }
    if change == "omitted":
        del verified["documents"]
    elif change == "stale":
        verified["documents"] = canonical_sha256({"providers": ["different"]})
    elif change == "target":
        receipt["target_database_oid"] = 13
    elif change == "unverified":
        receipt["verified_requirements"] = requirements[1:]
    check = Mock(return_value=receipt)

    def release():
        return restore.release_restored_database(
            db, restore_id="r", package_manifest_raw=package,
            core_manifest_raw=json.dumps({"external_requirements": requirements}).encode(),
            authority_reader=Mock(return_value=b"current"), runtime_identity=identity,
            runtime_guard=Mock(), verify_components=check, now=datetime.now(UTC),
        )

    if change == "complete":
        result = release()
        assert result["runtime_started"] is False
        assert result["status"] == "released_pending_commit"
        close.assert_called_once()
    else:
        with pytest.raises(restore.RestoreActivationRequired, match="component verification"):
            release()
        assert db.execute.call_count == 1
        close.assert_not_called()
    check.assert_called_once_with(db)

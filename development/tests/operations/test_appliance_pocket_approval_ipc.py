from hashlib import sha256
import json
from pathlib import Path
import socket
import time
from uuid import UUID, uuid4

import pytest

from eva.application.pocket_browser import PocketBrowserRejected
from eva.contracts.base import JsonValue
from eva.operations.appliance_pocket_approval_ipc import PocketApprovalClient, PocketApprovalServer


@pytest.fixture
def paired(tmp_path: Path):
    tmp_path.chmod(0o700)
    device = uuid4()
    cookie = "synthetic-paired-cookie"
    key = sha256(cookie.encode("ascii")).hexdigest()
    datum = tmp_path / "sessions.private.json"
    datum.write_text(json.dumps({
        "contract": "EvaApplianceSessions/v1",
        "sessions": {key: int(time.time()) + 600},
        "paired_devices": {key: {"grant_id": f"aps_{device.hex}", "form_factor": "owner_pocket", "label": "Fixture"}},
    }))
    return device, cookie, datum


def test_late_core_start_transfers_server_grant_not_cookie_and_then_fails_closed(tmp_path: Path, paired):
    device, cookie, pairing_file = paired
    wizard = PocketApprovalClient(tmp_path)
    assert wizard.current_voice_device(cookie) is None
    with pytest.raises(PocketBrowserRejected) as unavailable:
        wizard.status(cookie)
    assert unavailable.value.status_code == 503
    seen = []

    def core(operation: str, observed: UUID) -> dict[str, JsonValue]:
        seen.append((operation, observed))
        assert observed == device
        if operation == "voice":
            return {"approved": True}
        return {"state": "approved"} if operation == "status" else {"state": "pending", "code": "fixture"}

    srv = PocketApprovalServer(tmp_path, core)
    sock = tmp_path / "pocket-approval.sock"
    try:
        assert sock.stat().st_mode & 0o777 == 0o600
        assert wizard.status(cookie) == {"state": "approved"}
        assert wizard.begin(cookie) == {"state": "pending", "code": "fixture"}
        assert wizard.current_voice_device(cookie) == device
        assert seen == [("status", device), ("begin", device), ("voice", device)]
        for invalid in ("unknown-cookie", f"aps_{device.hex}", device.hex):
            with pytest.raises(PocketBrowserRejected) as denied:
                wizard.begin(invalid)
            assert denied.value.status_code == 403
        assert len(seen) == 3
        pairing_file.unlink()
        assert wizard.current_voice_device(cookie) is None
        with pytest.raises(PocketBrowserRejected) as revoked:
            wizard.begin(cookie)
        assert revoked.value.status_code == 403
        assert len(seen) == 3
    finally:
        srv.close()
    assert not sock.exists()


def test_refuses_untrusted_socket_path_and_unrecognized_requests(tmp_path: Path, paired):
    _, cookie, _ = paired
    sock = tmp_path / "pocket-approval.sock"
    other = tmp_path / "existing-file"
    other.write_text("unchanged")
    sock.symlink_to(other)
    wizard = PocketApprovalClient(tmp_path)
    def unreachable(_op, _device):
        pytest.fail("invalid operation reached Core")

    with pytest.raises(PocketBrowserRejected) as unavailable:
        wizard.status(cookie)
    assert unavailable.value.status_code == 503
    with pytest.raises(OSError):
        PocketApprovalServer(tmp_path, unreachable)
    assert other.read_text() == "unchanged"
    sock.unlink()
    tmp_path.chmod(0o750)
    with pytest.raises(OSError):
        PocketApprovalServer(tmp_path, unreachable)
    tmp_path.chmod(0o700)

    server = PocketApprovalServer(tmp_path, unreachable)
    try:
        for payload in (b"send aps_" + b"a" * 32 + b"\n", b"status not-a-grant\n", b"x" * 500 + b"\n"):
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(1)
                client.connect(str(sock))
                try:
                    client.sendall(payload)
                    assert client.recv(1) == b""
                except ConnectionResetError:
                    pass
        with pytest.raises(OSError):
            PocketApprovalServer(tmp_path, unreachable)
        sock.chmod(0o660)
        with pytest.raises(PocketBrowserRejected) as bad_mode:
            wizard.status(cookie)
        assert bad_mode.value.status_code == 503
    finally:
        server.close()

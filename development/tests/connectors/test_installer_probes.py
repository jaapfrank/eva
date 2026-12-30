from unittest.mock import Mock

import pytest

from eva.adapters.connectors.installer_agentmail_probe import AgentMailInstallerReadOnlyProbe
from eva.adapters.connectors.installer_home_assistant_probe import HomeAssistantInstallerReadOnlyProbe
from eva.application.installer import InstallerProviderProbeError


_TOKEN = memoryview(b"synthetic-token!")
_READY = b'{"message":"API running."}'


@pytest.mark.parametrize("secret", [b"x" * 15, b"x" * 8193, b" " * 16, b"x" * 15 + b"\x7f", b"\xff" * 16])
def test_bad_token_fails_before_network_access(monkeypatch, secret):
    probe = HomeAssistantInstallerReadOnlyProbe(base_url="http://home.local")
    resolve = Mock()
    monkeypatch.setattr(probe, "_resolve", resolve)
    with pytest.raises(InstallerProviderProbeError) as error:
        probe.read_only_probe(secret=memoryview(secret), timeout_seconds=2)
    assert error.value.reason_code == "unauthorized"
    resolve.assert_not_called()


@pytest.mark.parametrize("status,content_type,body,reason", [
    (200, "Application/JSON; charset=utf-8", _READY.ljust(16_384), "verified"),
    (200, "text/plain", _READY, "invalid_response"),
    (200, "application/json", _READY.ljust(16_385), "invalid_response"),
    (200, "application/json", b"{", "invalid_response"),
    (200, "application/json", b"[]", "invalid_response"),
    (200, "application/json", b"[" * 8_000 + b"]" * 8_000, "invalid_response"),
    (401, "", b"", "unauthorized"),
    (403, "", b"", "unauthorized"),
    (404, "", b"", "unreachable"),
    (500, "", b"", "unreachable"),
])
def test_home_probe_bounds_and_classifies_replies(monkeypatch, status, content_type, body, reason):
    probe = HomeAssistantInstallerReadOnlyProbe(base_url="http://home.local")
    connection = Mock()
    monkeypatch.setattr(probe, "_connect", Mock(return_value=connection))
    response = connection.getresponse.return_value
    response.status = status
    response.getheader.return_value = content_type
    response.read.return_value = body
    if reason == "verified":
        result = probe.read_only_probe(secret=_TOKEN, timeout_seconds=2)
        assert result.reason_code == reason
    else:
        with pytest.raises(InstallerProviderProbeError) as error:
            probe.read_only_probe(secret=_TOKEN, timeout_seconds=2)
        assert error.value.reason_code == reason
    assert connection.request.call_args.args == ("GET", "/api/")
    response.read.assert_called_once_with(16_385)
    connection.close.assert_called_once_with()


@pytest.mark.parametrize("failure,reason", [
    (None, "unauthorized"),
    (TimeoutError(), "timeout"),
    (OSError(), "unreachable"),
])
def test_agentmail_missing_inbox_and_transport_failures(monkeypatch, failure, reason):
    probe = AgentMailInstallerReadOnlyProbe(inbox_id="eva@agentmail.to")
    connection = Mock()
    monkeypatch.setattr(probe, "_connect", Mock(return_value=connection))
    connection.getresponse.side_effect = failure
    connection.getresponse.return_value.status = 404
    with pytest.raises(InstallerProviderProbeError) as error:
        probe.read_only_probe(secret=_TOKEN, timeout_seconds=2)
    assert error.value.reason_code == reason
    connection.close.assert_called_once_with()

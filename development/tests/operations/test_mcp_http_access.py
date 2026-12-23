from types import SimpleNamespace
from eva.operations.mcp_plugins import http_access


def test_burst_limits_are_independent_and_expire(monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: 1.0)
    monkeypatch.setattr(http_access, "time", clock)
    access = http_access.GatewayAccess()

    def check(token, *, register=False, copies=1):
        headers = [(b"Authorization", b"Bearer " + token)] * copies
        return access.check(headers, gateway="tool", registration="registry", allow_registration=register)

    assert check(b"registry") == check(b"tool", copies=2) == check(b"\xff") == 401
    assert [check(b"invalid") for _ in range(14)] == [401] * 13 + [429]
    assert [check(b"registry", register=True) for _ in range(17)] == [200] * 16 + [429]
    assert [check(b"tool") for _ in range(65)] == [200] * 64 + [429]
    clock.monotonic = lambda: 2.0
    assert check(b"tool") == check(b"registry", register=True) == 200
    assert check(b"registry") == 401

"""Two processes starting against different revisions of the built-in catalog."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.bootstrap.digital_worker_settings import digital_worker_settings
from eva.bootstrap.runtime_settings import RuntimeSettings
from eva.contracts.canonical_json import canonical_json_bytes
from eva.operations.appliance_mcp_gateway import build_appliance_gateway_catalog
from eva.providers.mcp_gateway import parse_mcp_gateway_catalog


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    (tmp_path / "secrets").mkdir()
    path = tmp_path / "private" / "mcp-gateway-catalog.json"
    path.parent.mkdir(mode=0o700)
    current = canonical_json_bytes(build_appliance_gateway_catalog())
    previous = build_appliance_gateway_catalog()
    previous["tools"] = previous["tools"][:-1]
    stale = canonical_json_bytes(previous)
    path.write_bytes(stale)
    path.chmod(0o600)
    monkeypatch.setenv("EVA_MCP_GATEWAY_CATALOG_FILE", str(path))
    monkeypatch.setenv("EVA_MCP_GATEWAY_URL", "http://127.0.0.1:44712/mcp")
    monkeypatch.delenv("EVA_EMBEDDED_GATEWAY_ENABLED", raising=False)
    seen = []

    def load():
        snapshot = path.read_text()
        seen.append(snapshot)
        specs = parse_mcp_gateway_catalog(snapshot)
        provider = SimpleNamespace(provider_id="mcp_gateway", settings=SimpleNamespace(specs=(*specs, object())))
        return SimpleNamespace(external_provider=SimpleNamespace(providers=(provider,)))

    monkeypatch.setattr(RuntimeSettings, "from_environment", staticmethod(load))
    return path, current, stale, seen


@pytest.mark.parametrize("missing", [False, True])
def test_worker_freezes_the_catalog_only_after_core_replaces_the_old_file(catalog, monkeypatch, missing):
    path, current, _, seen = catalog
    if missing:
        path.unlink()

    async def publish(delay):
        assert not seen and delay > 0
        new = path.with_suffix(".tmp")
        new.write_bytes(current)
        new.chmod(0o600)
        new.replace(path)

    monkeypatch.setattr(asyncio, "sleep", publish)
    settings = asyncio.run(digital_worker_settings())
    assert seen == [current.decode()]
    assert settings.external_provider is not None
    assert len(settings.external_provider.providers[0].settings.specs) == len(parse_mcp_gateway_catalog(current.decode())) + 1


def test_worker_rechecks_the_loaded_snapshot_after_atomic_replacement(catalog, monkeypatch):
    path, current, stale, seen = catalog
    path.write_bytes(current)
    read = RuntimeSettings.from_environment

    def replace_before_load():
        path.write_bytes(stale)
        return read()

    monkeypatch.setattr(RuntimeSettings, "from_environment", staticmethod(replace_before_load))
    async def delay(value):
        pass

    monkeypatch.setattr(asyncio, "sleep", delay)
    with pytest.raises(RuntimeError, match="timed out"):
        asyncio.run(digital_worker_settings())
    assert seen == [stale.decode()]


def test_a_persistently_old_catalog_cannot_enable_an_incompatible_lane(catalog, monkeypatch):
    path, _, stale, seen = catalog
    waits = []

    async def delay(value):
        waits.append(value)

    monkeypatch.setattr(asyncio, "sleep", delay)
    with pytest.raises(RuntimeError, match="timed out"):
        asyncio.run(digital_worker_settings())
    assert 0 < sum(waits) <= 20
    assert not seen and path.read_bytes() == stale


@pytest.mark.parametrize("external", ["disabled", "custom", "unmanaged", "remote"])
def test_external_catalog_ownership_stays_with_configured_provider(catalog, monkeypatch, external):
    path, _, _, _ = catalog
    if external == "remote":
        monkeypatch.setenv("EVA_MCP_GATEWAY_URL", "https://gateway.invalid/mcp")
    if external == "disabled":
        monkeypatch.setenv("EVA_EMBEDDED_GATEWAY_ENABLED", "false")
    if external == "custom":
        monkeypatch.setenv("EVA_MCP_GATEWAY_CATALOG_FILE", str(path.with_name("custom.json")))
    if external == "unmanaged":
        (path.parent.parent / "secrets").rmdir()
    loader = Mock(return_value=object())
    monkeypatch.setattr(RuntimeSettings, "from_environment", loader)
    assert asyncio.run(digital_worker_settings()) is loader.return_value
    loader.assert_called_once_with()

@pytest.mark.parametrize("reason", ["changed during permission preflight", "changed while it was read", "unsafe owner"])
def test_worker_retries_only_replacement_not_permission_errors(catalog, monkeypatch, reason):
    from eva.adapters.credentials import runtime_files

    path, current, _, seen = catalog
    path.write_bytes(current)
    monkeypatch.setenv("EVA_MCP_GATEWAY_URL", "http://gateway:44712/mcp")
    monkeypatch.setenv("EVA_EMBEDDED_GATEWAY_ENABLED", "force")
    reader = Mock(side_effect=[RuntimeError("EVA_MCP_GATEWAY_CATALOG_FILE " + reason), current.decode()])
    monkeypatch.setattr(runtime_files, "read_runtime_secret_file", reader)
    if reason == "unsafe owner":
        with pytest.raises(RuntimeError, match="unsafe owner"):
            asyncio.run(digital_worker_settings())
        assert not seen and reader.call_count == 1
    else:
        asyncio.run(digital_worker_settings())
        assert seen == [current.decode()] and reader.call_count == 2

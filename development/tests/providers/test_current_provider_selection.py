"""Configuration reads are local to one choice, never shared across admissions."""
import hashlib
from types import SimpleNamespace

import pytest

from eva.bootstrap.household_digital_work import HouseholdDigitalAuthority, with_household_digital
from eva.providers import bundled, runtime


def test_bad_provider_selection_stops_before_import(monkeypatch):
    monkeypatch.setenv("EVA_EXTERNAL_PROVIDER_PLUGINS", "home_assistant")
    monkeypatch.delenv("EVA_EXTERNAL_PROVIDERS_DISABLED", raising=False)
    monkeypatch.setattr(bundled, "optional_module", lambda key: pytest.fail("provider loaded"))
    with pytest.raises(RuntimeError, match="built-in provider"):
        runtime.load_external_provider_settings()


def test_household_selection_skips_unrelated_credentials_and_rechecks_actor(monkeypatch):
    reads = []
    actor = "household-device:device"
    grants = {hashlib.sha256(actor.encode()).hexdigest()}

    def current():
        reads.append(1)
        return SimpleNamespace(api_enabled=True, effect_principal_sha256_allowlist=set(grants))

    provider = SimpleNamespace(supports_household_digital_work=True, load_settings=current)
    other = SimpleNamespace(load_settings=lambda: pytest.fail("unrelated credential read"))
    monkeypatch.setattr(runtime, "_provider_factories", lambda: (other, provider))
    parent = SimpleNamespace(policy=SimpleNamespace(devices={"room": "device"}), validate_current=lambda: None)
    assert with_household_digital(parent, None) is parent and not reads
    authority = HouseholdDigitalAuthority(parent, object(), runtime.load_provider_digital_settings)
    authority.validate_actor(actor)
    assert len(reads) == 2
    grants.clear()
    with pytest.raises(ValueError, match="lacks HA access"):
        authority.validate_actor(actor)
    assert len(reads) == 3
    monkeypatch.setattr(runtime, "_provider_factories", lambda: (provider, provider))
    with pytest.raises(RuntimeError, match="multiple household"):
        runtime.load_provider_digital_settings()


def test_plugin_order_is_stable_and_disablement_is_live(monkeypatch):
    loaded = []

    def entry(name):
        def activate():
            loaded.append(name)
            return SimpleNamespace(provider_id=name, load_settings=lambda: None, build=lambda: None)

        return SimpleNamespace(name=name, load=activate)

    plugins = [entry("plugin_z"), entry("plugin_a")]
    monkeypatch.setattr(runtime.metadata, "entry_points", lambda: SimpleNamespace(select=lambda **kw: plugins))
    monkeypatch.setattr(bundled, "bundled_provider_factories", lambda **kw: ())
    monkeypatch.setenv("EVA_EXTERNAL_PROVIDER_PLUGINS", " plugin_z, plugin_a,plugin_a ")
    monkeypatch.delenv("EVA_EXTERNAL_PROVIDERS_DISABLED", raising=False)
    assert runtime.load_external_provider_settings() is None
    assert loaded == ["plugin_a", "plugin_z"]
    loaded.clear()
    monkeypatch.setenv("EVA_EXTERNAL_PROVIDERS_DISABLED", "plugin_a")
    assert runtime.load_external_provider_settings() is None
    assert loaded == ["plugin_z"]
    plugins.append(entry("plugin_z"))
    with pytest.raises(RuntimeError, match="duplicated"):
        runtime.load_external_provider_settings()
    assert loaded == ["plugin_z"]

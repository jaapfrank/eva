"""Registry and direct composition must preserve the same provider boundaries."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import create_autospec

from sqlalchemy import Engine

import pytest

from eva.providers.contracts import ExternalProviderSettings, LoadedProvider, ProviderContribution, RuntimeProviderFactory
from eva.providers.runtime import build_external_module_registry, build_external_provider_bundle


def _provider(provider_id, action, source=None):
    catalog = create_autospec(SimpleNamespace, instance=True)
    catalog.name = action
    port = create_autospec(SimpleNamespace, instance=True)
    port.action_names = (action,)
    contribution = ProviderContribution(
        provider_id,
        (catalog,),
        (port,),
        event_source=source,
        digital_action_names=(action,),
    )
    factory = create_autospec(RuntimeProviderFactory, instance=True)
    factory.provider_id = provider_id
    factory.build.side_effect = lambda settings, engine: settings
    return LoadedProvider(provider_id, factory, contribution)


def test_preserve_action_order_and_sensory_source():
    source = object()
    settings = ExternalProviderSettings((_provider("first", "read", source), _provider("second", "write")))
    direct = build_external_provider_bundle(settings, create_autospec(Engine, instance=True))
    registry = build_external_module_registry(settings, create_autospec(Engine, instance=True))
    assert direct is not None and registry is not None
    assert registry.build_provider_bundle() == direct
    assert direct.digital_action_names == ("read", "write")
    assert direct.event_source is source


@pytest.mark.parametrize(("changes", "reason"), [
    ({"provider_id": "other"}, "identity differs"),
    ({"digital_action_names": ("read",)}, "digital catalog differs"),
    ({"external_tools": ()}, "catalog and action routes differ"),
    ({"external_tools": (SimpleNamespace(action_names=("read",)),)}, "action route is duplicated"),
    ({"event_source": object()}, "multiple external sensory providers"),
    ({"conversation_tools": (SimpleNamespace(name="read"),), "digital_action_names": ()},
     "tool descriptor is duplicated"),
])
def test_both_paths_reject_invalid_contributions(changes, reason):
    second = _provider("second", "write")
    changed = replace(second, settings=replace(second.settings, **changes))
    settings = ExternalProviderSettings((_provider("first", "read", object()), changed))
    with pytest.raises(RuntimeError, match=reason):
        build_external_provider_bundle(settings, create_autospec(Engine, instance=True))
    with pytest.raises(RuntimeError, match=reason):
        registry = build_external_module_registry(settings, create_autospec(Engine, instance=True))
        assert registry is not None
        registry.build_provider_bundle()

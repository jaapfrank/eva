"""Registry and direct composition must preserve the same provider boundaries."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from eva.providers.contracts import ExternalProviderSettings, LoadedProvider, ProviderContribution
from eva.providers.runtime import build_external_module_registry, build_external_provider_bundle


def _provider(provider_id, action, source=None):
    contribution = ProviderContribution(
        provider_id,
        (SimpleNamespace(name=action),),
        (SimpleNamespace(action_names=(action,)),),
        event_source=source,
        digital_action_names=(action,),
    )
    return LoadedProvider(provider_id, SimpleNamespace(build=lambda settings, engine: settings), contribution)


def test_preserve_action_order_and_sensory_source():
    source = object()
    settings = ExternalProviderSettings((_provider("first", "read", source), _provider("second", "write")))
    direct = build_external_provider_bundle(settings, None)
    registry = build_external_module_registry(settings, None)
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
        build_external_provider_bundle(settings, None)
    with pytest.raises(RuntimeError, match=reason):
        build_external_module_registry(settings, None).build_provider_bundle()

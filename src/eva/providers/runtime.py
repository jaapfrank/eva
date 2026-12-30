"""Provider-owned runtime configuration behind generic bootstrap fields."""

from __future__ import annotations

from collections.abc import Iterable
from importlib import metadata
import os
import re
from typing import TYPE_CHECKING

import sqlalchemy as sa

from eva.application.conversation import ConversationExternalToolPort, ConversationToolDescriptor
from eva.providers.contracts import (
    ExternalProviderBundle,
    ExternalProviderSettings,
    LoadedProvider,
    ProviderContribution,
    RuntimeProviderFactory,
    ProviderServices,
)


if TYPE_CHECKING:
    from eva.application.module_registry import ModuleRegistry


def _items(name: str) -> tuple[str, ...]:
    return tuple(sorted({item.strip() for item in os.environ.get(name, "").split(",") if item.strip()}))


_PROVIDER_ID = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")
_ENTRY_POINT_GROUP = "eva2.external_providers"


def load_external_provider_settings() -> ExternalProviderSettings | None:
    """Load explicit provider factories without teaching bootstrap their semantics."""

    loaded: list[LoadedProvider] = []
    for factory in _provider_factories():
        settings = factory.load_settings()
        if settings is not None:
            loaded.append(LoadedProvider(factory.provider_id, factory, settings))
    if not loaded:
        return None
    return ExternalProviderSettings(tuple(loaded))


def build_external_provider_bundle(
    settings: ExternalProviderSettings | None,
    engine: sa.Engine,
) -> ExternalProviderBundle | None:
    if settings is None:
        return None

    def contributions(providers: tuple[LoadedProvider, ...]):
        seen = set()
        for loaded in providers:
            if loaded.provider_id in seen:
                raise RuntimeError("external provider ID is duplicated")
            seen.add(loaded.provider_id)
            yield loaded.provider_id, loaded.factory.build(loaded.settings, engine)

    return compose_provider_bundle(contributions(settings.providers))


def compose_provider_bundle(contributions: Iterable[tuple[str, ProviderContribution]]) -> ExternalProviderBundle:
    """Preserve factory order and bind each digital capability to its own catalog."""
    tools: list[ConversationToolDescriptor] = []
    routes: list[ConversationExternalToolPort] = []
    digital: list[str] = []
    events = []
    for expected_id, contribution in contributions:
        if contribution.provider_id != expected_id:
            raise RuntimeError("external provider contribution identity differs")
        names = {tool.name for tool in contribution.conversation_tools}
        if not names.issuperset(contribution.digital_action_names):
            raise RuntimeError("provider digital catalog differs")
        tools.extend(contribution.conversation_tools)
        routes.extend(contribution.external_tools)
        digital.extend(contribution.digital_action_names)
        if contribution.event_source is not None:
            events.append(contribution.event_source)
    descriptors = {tool.name for tool in tools}
    if len(descriptors) != len(tools):
        raise RuntimeError("external provider tool descriptor is duplicated")
    actions = [name for route in routes for name in route.action_names]
    action_names = set(actions)
    if len(actions) != len(action_names):
        raise RuntimeError("external provider action route is duplicated")
    if descriptors != action_names:
        raise RuntimeError("external provider catalog and action routes differ")
    if len(events) > 1:
        raise RuntimeError("multiple external sensory providers require a sidecar fan-in")
    return ExternalProviderBundle(
        conversation_tools=tuple(tools), external_tools=tuple(routes),
        event_source=events[0] if events else None, digital_action_names=tuple(digital),
    )


def _provider_factories() -> tuple[RuntimeProviderFactory, ...]:
    from eva.providers.bundled import bundled_provider_factories, bundled_provider_ids

    disabled = _items("EVA_EXTERNAL_PROVIDERS_DISABLED")
    if any(_PROVIDER_ID.fullmatch(value) is None for value in disabled):
        raise RuntimeError("EVA_EXTERNAL_PROVIDERS_DISABLED is invalid")
    builtins = tuple(bundled_provider_factories(exclude=disabled))
    requested = _items("EVA_EXTERNAL_PROVIDER_PLUGINS")
    if any(_PROVIDER_ID.fullmatch(provider_id) is None for provider_id in requested):
        raise RuntimeError("EVA_EXTERNAL_PROVIDER_PLUGINS is invalid")
    builtin_ids = bundled_provider_ids()
    if builtin_ids.intersection(requested):
        raise RuntimeError("a built-in provider must not be requested as a plugin")
    if set(disabled) - (builtin_ids | set(requested)):
        raise RuntimeError("disabled external provider is not registered")
    discovered = _entry_point_factories(tuple(name for name in requested if name not in disabled))
    factories = (*builtins, *discovered)
    ids = [factory.provider_id for factory in factories]
    if (
        any(_PROVIDER_ID.fullmatch(provider_id) is None for provider_id in ids)
        or len(ids) != len(set(ids))
    ):
        raise RuntimeError("external provider registry contains invalid identities")
    return factories


def _entry_point_factories(
    requested: tuple[str, ...],
) -> tuple[RuntimeProviderFactory, ...]:
    if not requested:
        return ()
    matches = [
        entry_point
        for entry_point in metadata.entry_points().select(group=_ENTRY_POINT_GROUP)
        if entry_point.name in requested
    ]
    if len({entry_point.name for entry_point in matches}) != len(matches):
        raise RuntimeError("an admitted external provider plugin is duplicated")
    selected = {entry_point.name: entry_point for entry_point in matches}
    if set(selected) != set(requested):
        raise RuntimeError("an admitted external provider plugin is not installed")
    factories: list[RuntimeProviderFactory] = []
    for provider_id in requested:
        loaded = selected[provider_id].load()
        factory = loaded() if isinstance(loaded, type) else loaded
        if (
            getattr(factory, "provider_id", None) != provider_id
            or not callable(getattr(factory, "load_settings", None))
            or not callable(getattr(factory, "build", None))
        ):
            raise RuntimeError("external provider plugin contract is invalid")
        factories.append(factory)
    return tuple(factories)


__all__ = [
    "ExternalProviderBundle",
    "ExternalProviderSettings",
    "LoadedProvider",
    "ProviderContribution",
    "RuntimeProviderFactory",
    "compose_provider_bundle",
    "build_external_module_registry",
    "build_external_provider_bundle",
    "load_external_provider_settings",
]


def build_external_module_registry(
    settings: ExternalProviderSettings | None,
    engine: sa.Engine,
) -> ModuleRegistry | None:
    """Register all loaded external providers on the unified ModuleRegistry."""

    if settings is None:
        return None
    from eva.application.module_registry import ModuleRegistry, ProviderModuleAdapter

    registry = ModuleRegistry()
    for loaded in settings.providers:
        registry.register(
            ProviderModuleAdapter(
                loaded.provider_id,
                lambda item=loaded: item.factory.build(item.settings, engine),
                execution_sources=tuple(getattr(loaded.factory, "execution_sources", ())),
            )
        )
    return registry


def build_provider_owner_media(provider_settings, runtime_settings, **identity):
    media = []
    for loaded in (() if provider_settings is None else provider_settings.providers):
        build = getattr(loaded.factory, "build_owner_media", None)
        if callable(build):
            item = build(loaded.settings, runtime_settings, **identity)
            if item is not None:
                media.append(item)
    if len(media) > 1:
        raise RuntimeError("multiple owner media providers are not selected")
    return media[0] if media else None


def build_provider_services(settings, context):
    tasks, owns_sensory = [], False
    for loaded in (() if settings is None else settings.providers):
        build = getattr(loaded.factory, "build_services", None)
        if not callable(build):
            continue
        contribution = build(loaded.settings, context)
        if not isinstance(contribution, ProviderServices):
            raise RuntimeError("provider service contribution differs")
        if contribution.owns_sensory_decisions and owns_sensory:
            raise RuntimeError("multiple providers claim sensory decisions")
        owns_sensory |= contribution.owns_sensory_decisions
        tasks.extend(contribution.tasks)
    return ProviderServices(tuple(tasks), owns_sensory)


def load_provider_digital_settings():
    configured = load_external_provider_settings()
    candidates = [item.settings for item in (() if configured is None else configured.providers)
                  if getattr(item.factory, "supports_household_digital_work", False) is True]
    if len(candidates) > 1:
        raise RuntimeError("multiple household digital providers are not selected")
    return candidates[0] if candidates else None

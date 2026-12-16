"""Reuse the private gateway's pinned configuration and owner checks for change detection."""


from pathlib import Path


def _public_reader(authority):
    from eva.operations.mcp_plugins.public_watch import PublicWatchReader

    path = getattr(authority, "_path", None)
    if not path:
        return None
    mandate = Path(path)
    if not mandate.is_absolute() or mandate.parts[-2:] != ("private", "mcp-owner-mandate.json"):
        return None
    return PublicWatchReader(mandate.parent.parent / "work/model-providers/vault-services.json", mandate)


def _registered_reader(bundle):
    from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
    from eva.adapters.postgres.mcp_connector_registry import PostgresMcpConnectorRegistry
    from eva.adapters.postgres.registered_watch import RegisteredWatch
    from eva.providers.mcp_registration import McpRegistrationToolAdapter

    registries = [route._provider.registry for route in bundle.external_tools
                  if isinstance(route, PostgresExternalConversationTools)
                  and isinstance(route._provider, McpRegistrationToolAdapter)]
    if len(registries) == 1 and isinstance(registries[0], PostgresMcpConnectorRegistry):
        return RegisteredWatch(registries[0])
    return None


def configured_watch_source(engine, bundle):
    from eva.adapters.postgres.work_watch_source import WorkWatchSource
    from eva.providers.procedure_reference_actions import ProcedureReferenceActions

    routes = [route for route in getattr(bundle, "external_tools", ())
              if isinstance(route, ProcedureReferenceActions)]
    if len(routes) != 1 or not callable(routes[0].authorize_turn):
        return None
    route = routes[0]
    return WorkWatchSource(engine, authority=route.authority, authorize_turn=route.authorize_turn,
                           gateway_factory=route.gateway_factory, load_source_turn=route.source_loader,
                           registered=_registered_reader(bundle), public=_public_reader(route.authority))

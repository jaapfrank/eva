"""Reuse the private gateway's pinned configuration and owner checks for change detection."""


def configured_watch_source(engine, bundle):
    from eva.adapters.postgres.work_watch_source import WorkWatchSource
    from eva.providers.procedure_reference_actions import ProcedureReferenceActions

    routes = [route for route in getattr(bundle, "external_tools", ())
              if isinstance(route, ProcedureReferenceActions)]
    if len(routes) != 1 or not callable(routes[0].authorize_turn):
        return None
    route = routes[0]
    return WorkWatchSource(engine, authority=route.authority, authorize_turn=route.authorize_turn,
                           gateway_factory=route.gateway_factory, load_source_turn=route.source_loader)

"""Choose duplicate or specialized schemas that Eva can discover on demand (#76)."""

# Expose 7 sharp core MCP tools + `discover_tools` (< 650 schema tokens total)
# directly on Turn 1. Specialized tools remain 1-hop discoverable via `discover_tools`.
_ALWAYS_VISIBLE_APPLIANCE_TOOLS = frozenset(
    {
        "discover_tools",
        "discover_network_and_vault",
        "request_owner_connection",
        "use_vault_service",
        "build_and_run_capability",
        "beheer_gezins_kennisbank",
        "voer_systeem_en_engineering_uit",
        "aide2_zelfontwikkeling_en_herstel",
    }
)

_DEFERRED_SECONDARY_HA_AND_PROC_TOOLS = (
    "home_assistant_request",
    "read_home_assistant_inventory",
    "set_home_assistant_light",
    "set_home_assistant_switch",
    "read_home_assistant_history",
    "read_home_assistant_state",
    "create_home_assistant_state_automation",
    "designate_reusable_procedure",
    "list_reusable_procedures",
    "resolve_reusable_procedure",
)


def discoverable_contact_actions(provider_settings):
    """Defer specialized gateway & secondary admin tools while keeping core tools direct."""
    if provider_settings is None:
        return ()
    providers = {item.provider_id: item.settings for item in provider_settings.providers}
    gateway = providers.get("mcp_gateway")
    autonomy = providers.get("mcp_autonomy")
    if gateway is None or getattr(autonomy, "configured_catalog", None) != gateway:
        return ()
    deferred = [
        spec.descriptor.name
        for spec in gateway.specs
        if spec.descriptor.name not in _ALWAYS_VISIBLE_APPLIANCE_TOOLS
    ]
    if "home_assistant" in providers or "procedure_references" in providers:
        deferred.extend(_DEFERRED_SECONDARY_HA_AND_PROC_TOOLS)
    return tuple(deferred)

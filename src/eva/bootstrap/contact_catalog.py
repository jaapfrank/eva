"""Choose duplicate or specialized schemas that Eva can discover on demand (#76)."""

# Baseline for gateways without a dedicated private-source reader.
_ALWAYS_VISIBLE_APPLIANCE_TOOLS = frozenset(
    {
        "discover_tools",
        "build_and_run_capability",
        "maak_en_publiceer_creatie",
        "use_vault_service",
        "beheer_gezinsbord",
        "beheer_wandscherm",
        "beheer_gezins_kennisbank",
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
    names = tuple(spec.descriptor.name for spec in gateway.specs)
    visible = _ALWAYS_VISIBLE_APPLIANCE_TOOLS | {"read_personal_source"}
    # On a fully equipped appliance, prioritize daily family actions, private
    # reads and creation. Screen administration stays one discovery call away.
    if visible.issubset(names):
        visible = visible - {"beheer_wandscherm"}
    # Keep the new login flow direct. Older catalogs still expose the screen
    # tools and can discover the connection form when required.
    if "read_personal_source" in names or "discover_tools" not in names:
        visible = visible | {"request_owner_connection"}
    deferred = [name for name in names if name not in visible]
    if "home_assistant" in providers or "procedure_references" in providers:
        deferred.extend(_DEFERRED_SECONDARY_HA_AND_PROC_TOOLS)
    return tuple(deferred)

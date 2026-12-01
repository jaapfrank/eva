"""Choose duplicate schemas that the contact model can discover on demand."""

# Eva's universal appliance tools MUST stay directly visible on Turn 1 of `contact_model`
# so Eva can always inspect/enable modules, read/use her vault, query the family knowledge bank,
# emit interactive Generative Spatial UI cards, manage the Family Board, read live web pages,
# and write/run custom Python skills without saying "ik kan dat niet".
_ALWAYS_VISIBLE_APPLIANCE_TOOLS = frozenset(
    {
        "discover_network_and_vault",
        "request_owner_connection",
        "use_vault_service",
        "build_and_run_capability",
        "beheer_gezins_kennisbank",
        "toon_interactieve_kaart",
        "beheer_gezinsbord",
        "lees_webpagina_diep",
        "bestuur_echte_browser",
        "maak_en_publiceer_creatie",
        "beheer_autonome_missies",
        "aide2_zelfontwikkeling_en_herstel",
        "voer_systeem_en_engineering_uit",
        "beheer_werkgeheugen_en_skills",
    }
)


def discoverable_contact_actions(provider_settings):
    """Defer only the exact gateway catalog exposed by the connector registry.

    Matching all settings retains the original endpoint and principal policy.
    The model additionally requires authorized discovery tools on the current
    turn before omitting any direct schema.
    """
    if provider_settings is None:
        return ()
    providers = {item.provider_id: item.settings for item in provider_settings.providers}
    gateway = providers.get("mcp_gateway")
    autonomy = providers.get("mcp_autonomy")
    if gateway is None or getattr(autonomy, "configured_catalog", None) != gateway:
        return ()
    return tuple(
        spec.descriptor.name
        for spec in gateway.specs
        if spec.descriptor.name not in _ALWAYS_VISIBLE_APPLIANCE_TOOLS
    )

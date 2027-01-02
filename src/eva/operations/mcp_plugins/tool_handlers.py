"""Named MCP entry points. Only callables in the built-in catalog are dispatchable."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from eva.operations.mcp_plugins import UniversalIntegrationHub


def discover_tools(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    return hub.discover_tools_catalog(str(args.get("query") or ""))


def discover_network_and_vault(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    return hub.discover_overview(scan_lan=bool(args.get("scan_lan", False)))


def request_owner_connection(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    return hub.record_connection_request(args)


def use_vault_service(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    try:
        extra = json.loads(str(args.get("params_json") or "{}"))
    except ValueError:
        extra = {}
    return hub.execute_service(
        str(args.get("service_id") or ""), str(args.get("operation") or "summary"),
        extra if isinstance(extra, dict) else {},
    )


def build_and_run_capability(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    return hub.handle_capability_tool(args, autonomous=True)


def beheer_gezins_kennisbank(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    return hub.handle_knowledge_bank_tool(args)


def toon_interactieve_kaart(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    return hub.handle_spatial_card_tool(args)


def beheer_gezinsbord(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    result = hub.handle_family_board_tool(args)
    # A verified write is a receipt, not a request for all household notes.
    # An explicit overview remains available through the same tool.
    if result.get("ok") is True and result.get("verified_by") == "home_assistant_readback":
        return {key: value for key, value in result.items() if key != "gezinsbord"}
    return result


def lees_webpagina_diep(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    return hub.handle_deep_web_read_tool(args)


def bestuur_echte_browser(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    return hub.handle_browser_tool(args)


def maak_en_publiceer_creatie(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    return hub.handle_creation_tool(args)


def beheer_autonome_missies(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    return hub.handle_missions_tool(args)


def beheer_dagelijkse_automatiseringen(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    return hub.handle_scheduled_automations_tool(args)


def aide2_zelfontwikkeling_en_herstel(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    return hub.handle_aide2_tool(args, autonomous=True)


def voer_systeem_en_engineering_uit(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    return hub.handle_engineering_tool(args)


def beheer_github_issues(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    return hub.handle_github_issues_tool(args)


def beheer_wandscherm(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    return hub.handle_wall_dashboard_tool(args)


def beheer_eva_extensies(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    return hub.handle_eva_extensions_tool(args)


def beheer_werkgeheugen_en_skills(hub: UniversalIntegrationHub, args: dict[str, Any]) -> dict[str, Any]:
    return hub.handle_hermes_memory_and_skills_tool(args)

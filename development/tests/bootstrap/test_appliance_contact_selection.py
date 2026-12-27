"""Measure the effective first-turn catalog on both appliance generations."""
import json
from types import SimpleNamespace as NS

import pytest
import tiktoken

from eva.bootstrap.contact_catalog import discoverable_contact_actions
from eva.operations.mcp_plugins.catalog import build_appliance_gateway_catalog
from eva.providers.mcp_gateway import parse_mcp_gateway_catalog
from eva.providers.smart_home_fast_actions import SMART_HOME_LIVE


@pytest.mark.parametrize("private_reader", [False, True])
def test_direct_selection_preserves_the_installed_bindings_and_budget(private_reader):
    specs = parse_mcp_gateway_catalog(json.dumps(build_appliance_gateway_catalog()))
    gateway = NS(specs=tuple(s for s in specs if private_reader or s.descriptor.name != "read_personal_source"))
    original = [s.configuration_sha256 for s in gateway.specs]
    settings = NS(providers=(NS(provider_id="mcp_gateway", settings=gateway),
                             NS(provider_id="mcp_autonomy", settings=NS(configured_catalog=gateway))))
    deferred = discoverable_contact_actions(settings)
    visible = [s.descriptor for s in gateway.specs if s.descriptor.name not in deferred]
    names = {t.name for t in visible}
    assert {"build_and_run_capability", "maak_en_publiceer_creatie", "use_vault_service",
            "beheer_gezins_kennisbank", "beheer_gezinsbord", "discover_tools"} <= names
    assert ("read_personal_source" in names) == private_reader
    assert ("beheer_wandscherm" in deferred) == private_reader
    assert ("beheer_wandscherm" in names) != private_reader
    assert [s.configuration_sha256 for s in gateway.specs] == original
    functions = [{"type": "function", "name": t.name, "description": t.description, "parameters": t.input_schema}
                 for t in (*visible, SMART_HOME_LIVE)]
    assert len(tiktoken.get_encoding("o200k_base").encode(json.dumps(functions, ensure_ascii=False))) < 1800

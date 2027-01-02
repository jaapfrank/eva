"""Installer and runtime must agree on every v2 limit, scope and source hash."""
from dataclasses import replace
import os
from pathlib import Path
import subprocess
import sys

import pytest

from eva.application.appliance_setup import build_budget_for_tier
from eva.contracts.canonical_json import canonical_json_bytes
from eva.contracts.runtime_budget import RuntimeResourceBudget, RuntimeResourceBudgetError


# Independent contract limits, in diagnostic order.
LIMITS = [
    ("recall_context_tokens", "recall context", 2_000, 4_000),
    ("retrieval_nodes", "retrieval nodes", 20, 100),
    ("max_input_tokens", "input tokens", 4_000, 65_536),
    ("max_output_tokens", "output tokens", 100, 1_200),
    ("profile_context_tokens", "profile context", 100, 1_000),
    ("memory_records_per_person", "memory records", 100, 10_000),
    ("memory_bytes_per_person", "memory bytes", 1_048_576, 104_857_600),
    ("memory_records_per_group", "group memory records", 0, 100_000),
    ("memory_bytes_per_group", "group memory bytes", 0, 1_073_741_824),
    ("memory_records_per_project", "project memory records", 0, 100_000),
    ("memory_bytes_per_project", "project memory bytes", 0, 1_073_741_824),
    ("memory_records_per_installation", "installation memory records", 100, 1_000_000),
    ("memory_bytes_per_installation", "installation memory bytes", 1_048_576, 10_737_418_240),
    ("retention_days", "retention days", 7, 3_650),
    ("background_reflections_per_person_day", "person reflection count", 0, 100),
    ("background_reflections_per_installation_day", "installation reflection count", 0, 1_000),
    ("external_monthly_spend_cap_eur_cents", "external spend cap", 0, 1_000_000),
]


def read(raw):
    return RuntimeResourceBudget.from_bytes(raw, expected_tenant_id="home", expected_installation_id="local")


@pytest.mark.parametrize(("tier", "euros", "digest"), [
    ("compact", -1, "b2199e8bad3ab740922ede73c7040ca13a07376abd74930a66f2a2a6b62acb06"),
    ("standard", 15, "d70806327decf93b1085747d616ec4e7030c612a71205edcc3651f42fc972f0e"),
    ("performance", 12_345, "e3f0d8f4ed8502c439810be170fae7ccbf5cc6d0c847236f49288bdc0914fbfe"),
])
def test_existing_hardware_tiers_retain_their_exact_hash(tier, euros, digest):
    budget = build_budget_for_tier(tier, tenant_id="home", installation_id="local", monthly_spend_eur=euros)
    assert budget.source_budget_sha256 == digest
    assert read(budget.to_bytes()) == budget


@pytest.mark.parametrize("index", [2, 3])
def test_every_limit_includes_its_exact_endpoints(index):
    limits = {row[0]: row[index] for row in LIMITS}
    budget = RuntimeResourceBudget.from_limits(tenant_id="home", installation_id="local", **limits)
    assert read(budget.to_bytes()).budget_payload() == {
        "contract": "EvaInstallerBudget/v2", "unknown_cost_policy": "block_autonomous_spend", **limits,
    }


@pytest.mark.parametrize(("field", "label", "lo", "hi"), LIMITS)
def test_outside_values_and_nonintegers_fail_before_hash_comparison(field, label, lo, hi):
    budget = build_budget_for_tier("compact", tenant_id="home", installation_id="local")
    for value in (lo - 1, hi + 1, True, float(lo), str(lo)):
        with pytest.raises(RuntimeResourceBudgetError) as error:
            replace(budget, **{field: value})
        assert str(error.value) == f"runtime budget {label} is outside the safe range"


@pytest.mark.parametrize(("overrides", "message"), [
    ({"unknown_cost_policy": "allow", "recall_context_tokens": 1}, "cost policy differs"),
    ({"recall_context_tokens": 1, "retrieval_nodes": 1}, "recall context is outside"),
    ({"memory_records_per_group": 0}, "group memory records and bytes"),
    ({"memory_bytes_per_project": 0}, "project memory records and bytes"),
    ({"memory_records_per_installation": 100}, "installation memory record budget"),
    ({"memory_bytes_per_installation": 1_048_576}, "installation memory byte budget"),
    ({"background_reflections_per_installation_day": 0}, "installation reflection budget"),
    ({"max_output_tokens": 1_000}, "source hash differs"),
])
def test_invalid_stored_budget_preserves_first_diagnostic(overrides, message):
    payload = build_budget_for_tier("compact", tenant_id="home", installation_id="local").to_payload()
    values = payload["budget"]
    assert isinstance(values, dict)
    values.update(overrides)
    with pytest.raises(RuntimeResourceBudgetError, match=message):
        read(canonical_json_bytes(payload))


def test_scope_and_closed_shape_are_checked_before_the_stored_hash():
    payload = build_budget_for_tier("compact", tenant_id="home", installation_id="elsewhere").to_payload()
    payload["source_budget_sha256"] = None
    with pytest.raises(RuntimeResourceBudgetError, match="scope differs"):
        read(canonical_json_bytes(payload))
    values = payload["budget"]
    assert isinstance(values, dict)
    values["extra"] = 0
    with pytest.raises(RuntimeResourceBudgetError, match="values are invalid"):
        read(canonical_json_bytes(payload))
    del values["extra"], values["unknown_cost_policy"]
    with pytest.raises(RuntimeResourceBudgetError, match="values are invalid"):
        read(canonical_json_bytes(payload))


def test_standalone_settings_read_installer_budget_without_eva_extensions(private_tmp_path):
    dsn = private_tmp_path / "dsn"
    dsn.write_text("postgresql://unused")
    dsn.chmod(0o600)
    env = {k: v for k, v in os.environ.items() if not k.startswith("EVA_")}
    env.update(EVA_DATABASE_DSN_FILE=str(dsn), EVA_HINDSIGHT_URL="disabled://test",
               EVA_RUNTIME_TENANT_ID="home", EVA_RUNTIME_INSTALLATION_ID="local",
               EVA_RUNTIME_RESOURCE_BUDGET_FILE=str(private_tmp_path / "budget"))
    script = """
import os, sys
from pathlib import Path
sys.modules["eva_dialogue_rs"] = sys.modules["eva_text_rs"] = None
from eva.application.appliance_setup import build_budget_for_tier
from eva.providers.bundled import bundled_provider_ids
from eva.bootstrap.runtime_settings import RuntimeSettings
os.environ["EVA_EXTERNAL_PROVIDERS_DISABLED"] = ",".join(bundled_provider_ids())
budget = build_budget_for_tier("standard", tenant_id="home", installation_id="local")
path = Path(os.environ["EVA_RUNTIME_RESOURCE_BUDGET_FILE"])
path.write_bytes(budget.to_bytes())
path.chmod(0o600)
settings = RuntimeSettings.from_environment()
assert settings.runtime_resource_budget == budget
assert (settings.hindsight_recall_max_tokens, settings.hindsight_recall_node_budget) == (3000, 60)
"""
    subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[3] / "src",
                   env=env, check=True)

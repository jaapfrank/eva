"""Compare installed provider, research and digital-work release fingerprints.

No model request, task admission, token content or authority change is involved.
Run after a shared provider deployment, before declaring its worker route ready.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import json
import subprocess

# Run inside the installed environment. Never call policy() here, as it
# can admit or revoke a mandate. Identical workers can BOTH be stale.
INITIATIVE_CHECK = """
import os
import sys
data = {}
from eva.adapters.credentials.runtime_files import read_runtime_secret_file
path = os.environ.get("EVA_INITIATIVE_MANDATE_FILE")
base = os.environ.get("EVA_MCP_AUTONOMY_MANDATE_FILE")
if not path and base:
    sibling = Path(base).with_name("initiative-mandate.json")
    if sibling.exists() or sibling.is_symlink():
        path = str(sibling)
if path:
    data = json.loads(read_runtime_secret_file(path, setting_name="EVA_INITIATIVE_MANDATE_FILE"))
    if data.get("enabled") is True and "digital_work" in data:
        digital = data["digital_work"]
        if (not isinstance(digital, dict)
                or digital.get("worker_profile_release_sha256") != digital_release["worker_profile_release_sha256"]):
            report["initiative_profile_mismatch"] = True
if "--require-self-repair" in sys.argv:
    # Necessary configuration only. No policy() call, incident or grant change.
    digital = data.get("digital_work", {})
    allowed = digital.get("capability_ids") if isinstance(digital, dict) else None
    required = {"manage_own_runtime_repair", "write_programming_file"}
    repair = data.get("self_repair")
    if data.get("enabled") is not True:
        reason = "disabled"
    elif (not isinstance(repair, dict) or repair.get("enabled") is not True
          or set(repair) - {"digital_work"} != {"enabled", "authorization_source"}
          or not isinstance(repair.get("authorization_source"), str)
          or not repair["authorization_source"].strip() or len(repair["authorization_source"]) > 1000):
        reason = "no_repair_authorization"
    elif "digital_work" in repair:
        from eva.adapters.postgres.initiative_execution import valid_repair_profile
        separate = repair["digital_work"]
        if (data.get("capabilities") != [] or "component_maintenance" in data
                or not valid_repair_profile(digital, separate)
                or set(digital) != {"worker_profile_release_sha256", "capability_ids"}
                or allowed not in (["save_private_draft", "save_work_progress"],
                                   ["save_work_progress", "save_private_draft"])):
            reason = "invalid_repair_profile"
        elif not set(separate["capability_ids"]).issubset(digital_profile.grant().capability_ids):
            reason = "missing_tools"
        else:
            from eva.contracts.canonical_json import canonical_sha256
            report["repair_profile"] = canonical_sha256(sorted(separate["capability_ids"]))
            reason = "configured"
    elif isinstance(allowed, list) and "save_private_draft" in allowed:
        reason = "isolated_drafts"
    elif (not isinstance(allowed, list) or not all(isinstance(tool, str) for tool in allowed)
          or not required.issubset(allowed) or not required.issubset(digital_profile.grant().capability_ids)):
        reason = "missing_tools"
    else:
        reason = "configured"
    report["repair_config"] = reason
"""

PROBE = """
from dataclasses import asdict
from pathlib import Path
import json
import sys
from eva.bootstrap.runtime import RuntimeSettings
from eva.bootstrap.delegated_work_service import _provider_release
from eva.bootstrap.delegated_research import (
    build_public_research_composition, HouseholdResearchProfile,
)
if sys.argv[1] == 'worker':
    from eva.bootstrap.delegated_work_service import OpenAIDelegatedWorkSettings, _research_composition
    settings = OpenAIDelegatedWorkSettings.from_environment()
    if not settings.research_enabled:
        raise RuntimeError('The installed worker has public research disabled')
    _, profile = _research_composition(settings)
else:
    s = RuntimeSettings.from_environment()
    if not s.delegated_research_enabled:
        raise RuntimeError("The installed core has public research disabled")
    _, profile = build_public_research_composition(
        model_access_lease_file=Path(s.conversation_auth_file),
        resource_budget=s.runtime_resource_budget,
    )
# Initiative sources also belong to the digital-work release; research-only
# agreement cannot prove that a worker will claim newly admitted digital tasks.
import sqlalchemy as sa
from eva.adapters.postgres.connection import sqlalchemy_postgres_dsn
from eva.bootstrap.delegated_digital_composition import _digital_provider, build_digital_profile
from eva.bootstrap.completed_contributions import with_completed_contributions
from eva.providers.runtime import build_external_provider_bundle
from eva.providers.contracts import ExternalProviderSettings
runtime = RuntimeSettings.from_environment()
if sys.argv[1] == 'worker':
    from uuid import UUID
    from eva.adapters.postgres.operational_timeline import TimelineScope
    if not settings.digital_enabled:
        raise RuntimeError('The installed worker has digital work disabled')
    if TimelineScope(UUID(runtime.dashboard_tenant_id), UUID(runtime.dashboard_installation_id)) != settings.service.scope:
        raise RuntimeError('The installed digital worker scope differs')
if runtime.household_work_config_file is not None:
    from uuid import UUID
    from eva.adapters.postgres.operational_timeline import TimelineScope
    from eva.bootstrap.household_work_composition import load_household_work_authority
    load_household_work_authority(
        runtime.household_work_config_file,
        scope=TimelineScope(UUID(runtime.dashboard_tenant_id), UUID(runtime.dashboard_installation_id)),
        profile=profile, model_lease_file=Path(runtime.conversation_auth_file))
if not runtime.delegated_digital_enabled:
    raise RuntimeError('The installed runtime has digital work disabled')
engine = sa.create_engine(sqlalchemy_postgres_dsn(runtime.database_dsn))
try:
    providers = ExternalProviderSettings(tuple(p for p in runtime.external_provider.providers
                                              if _digital_provider(p)))
    bundle = with_completed_contributions(runtime, engine,
        build_external_provider_bundle(providers, engine))
    digital_profile = build_digital_profile(runtime, bundle)
    digital_release = asdict(digital_profile.release)
finally:
    engine.dispose()
report = {
    'digital_work': digital_release,
    'shared_provider': asdict(_provider_release()),
    'public_research': asdict(profile.release),
    'household_research': asdict(HouseholdResearchProfile(**asdict(profile)).release),
}
""" + INITIATIVE_CHECK + "\nprint(json.dumps(report))\n"


def installed_profiles(container: str, role: str, *flags: str) -> dict:
    result = subprocess.run(
        ["docker", "exec", "-i", container, "python", "-", role, *flags],
        input=PROBE, text=True, capture_output=True, check=True, timeout=30,
    )
    return json.loads(result.stdout)


def systemd_profile(role: str) -> tuple[dict, dict]:
    """Run the existing read-only probe as the local service account, using its active overlay."""
    import os
    import pwd

    if role not in {"core", "worker"}:
        raise ValueError("unknown service")
    unit = f"eva2-local-{role}.service"
    def pid():
        value = subprocess.run(["systemctl", "show", "-p", "MainPID", "--value", unit],
            capture_output=True, timeout=4, check=True, text=True).stdout.strip()
        if not value.isdecimal() or int(value) <= 1:
            raise RuntimeError("service unavailable")
        return Path("/proc") / value

    proc = pid()
    uid = proc.stat().st_uid
    if not uid or os.geteuid() not in (0, uid):
        raise PermissionError("unexpected service user")
    account = pwd.getpwuid(uid)
    env = dict(item.split("=", 1) for item in (proc / "environ").read_text().split("\0") if item)
    if env.get("EVA_CHARACTER_VOICE_OVERLAY", role) != role:
        raise RuntimeError("unexpected role")
    # Worker can be a native launcher. Both services share this installed virtual environment.
    interpreter = Path(account.pw_dir) / ".venvs/eva/bin/python"
    result = subprocess.run([interpreter, "-B", "-", role], input=PROBE, text=True,
        cwd="/opt/eva2", env=env, capture_output=True, timeout=30, check=True,
        user=uid if os.geteuid() == 0 else None, group=account.pw_gid if os.geteuid() == 0 else None,
        extra_groups=os.getgrouplist(account.pw_name, account.pw_gid) if os.geteuid() == 0 else None)
    report = json.loads(result.stdout)
    if proc != pid() or not isinstance(report, dict) or not report.get("digital_work"):
        raise RuntimeError("profile unavailable")
    return report, {key: env.get(key) for key in (
        "EVA_DELEGATED_WORK_ENABLED", "EVA_DELEGATED_RESULT_DELIVERY_ENABLED",
        "EVA_TELEGRAM_BOT_TOKEN_FILE", "EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE",
        "EVA_INITIATIVE_MANDATE_FILE", "EVA_MCP_AUTONOMY_MANDATE_FILE") if key in env}


def profile_differences(core: dict, worker: dict) -> list[str]:
    stale = "initiative_profile_mismatch"
    mismatches = [name for name in sorted((core.keys() | worker.keys()) - {stale})
                  if core.get(name) != worker.get(name)]
    if core.get(stale) or worker.get(stale):
        mismatches.append("initiative_worker_profile")
    return mismatches


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", default="eva2-managed-b-slot3-core")
    parser.add_argument("--worker", default="eva2-managed-b-slot3-delegated-work-worker-1")
    parser.add_argument("--write", type=Path)
    parser.add_argument("--require-self-repair", action="store_true",
                        help="Require repair configuration on both roles. Does not authorize or execute work.")
    args = parser.parse_args()
    flags = ["--require-self-repair"] if args.require_self_repair else []
    core, worker = installed_profiles(args.core, "core", *flags), installed_profiles(args.worker, "worker", *flags)
    mismatches = profile_differences(core, worker)
    if args.require_self_repair:
        for role, value in (("core", core), ("worker", worker)):
            reason = value.get("repair_config")
            if reason != "configured":
                if reason not in ("disabled", "isolated_drafts", "no_repair_authorization",
                                  "missing_tools", "invalid_repair_profile"):
                    reason = "unknown"
                mismatches.append(f"{role}_repair_{reason}")
    report = {"contract": "EvaInstalledResearchCompatibility/v1",
              "compatible": not mismatches, "mismatched_profiles": mismatches,
              "core": core, "worker": worker,
              "scope": "Shared provider, digital work, private and household public research; no task success claim."}
    if args.write:
        args.write.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({key: report[key] for key in
                      ("contract", "compatible", "mismatched_profiles", "scope")}))
    return int(bool(mismatches))


if __name__ == "__main__":
    raise SystemExit(main())

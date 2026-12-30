"""Host-selected, source-bound profile for private digital background work."""
from dataclasses import dataclass
import hashlib
from pathlib import Path

from eva.application.task_runtime import engine
from eva.adapters.postgres.delegated_work import DelegatedWorkReleaseSelector
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.delegated_digital_work import (
    DelegatedDigitalWorkGrant,
    CODEX_SESSION,
)


DIGITAL_PROFILE_ID = "worker:digital-work:v4"
DIGITAL_OUTPUT_SHA256 = canonical_sha256({
    "contract": "EvaDigitalWorkOutput/v4", "format": "grounded_conversation_reply",
    "tool_evidence": "indexed_verified_connector_receipts", "semantic_verification": False,
})
_ROOT = Path(__file__).resolve().parents[1]
_SOURCES = (
    "contracts/delegated_work.py", "contracts/delegated_digital_work.py",
    "bootstrap/delegated_digital_profile.py", "bootstrap/household_work_corrections.py",
    "bootstrap/background_research.py", "bootstrap/codex_projects.py", "bootstrap/codex_work.py",
    "bootstrap/codex_handoff.py", "adapters/connectors/codex_session.py", "adapters/connectors/codex_catalog.py",
    "adapters/postgres/scheduled_work.py", "adapters/postgres/work_corrections.py",
    "application/background_execution.py", "application/independent_work.py", "application/initiative_execution.py",
    "application/free_will.py", "adapters/postgres/initiative_adoption.py",
    "adapters/postgres/initiative_execution.py", "bootstrap/native_initiative_work.py",
    "bootstrap/native_work_assets.py",
    "adapters/postgres/owner_initiatives.py", "application/personal_interests.py",
    "bootstrap/runtime_settings.py", "bootstrap/delegated_work_service.py",
    "contracts/dashboard_access_token.py", "contracts/tool_deadlines.py",
    "application/conversation.py", "application/cancellation.py",
    "adapters/postgres/background_model_journal.py",
    "adapters/postgres/conversation_journal.py", "adapters/postgres/conversation_actions.py",
    "adapters/postgres/external_conversation_tools.py", "adapters/postgres/delegated_work.py",
    "operations/delegated_work_worker.py",
)


@dataclass(frozen=True, slots=True)
class DelegatedDigitalProfile:
    """Configuration comes from the admitted host route, never model-selected URLs."""
    model_profile_id: str
    configuration_sha256: str
    engine_release_sha256: str
    capability_ids: tuple[str, ...]
    execution_source_sha256: tuple[tuple[str, str], ...]
    maximum_model_runs: int = 8
    maximum_completed_model_responses: int = 8
    maximum_tool_calls: int = 6
    maximum_input_tokens: int = 65_536
    maximum_output_tokens: int = 4_000
    maximum_response_input_tokens: int | None = None
    maximum_response_output_tokens: int | None = None
    timeout_seconds: int = 300
    maximum_cost_usd_micros: int | None = None
    historical_grants: tuple[DelegatedDigitalWorkGrant, ...] = ()

    def __post_init__(self):
        engine().delegation_profile(self)

    def grant(self):
        return engine().delegation_grant(self)

    def compatible_grants(self):
        """Accept exact historical envelopes without upgrading an admitted attempt."""
        return engine().delegation_grants(self)

    def accepts_grant(self, grant):
        return engine().delegation_accepts(self, grant)

    def accepts_prior_profile(self, grant, profile_release):
        """Historical reads require both the original release and budget."""
        return profile_release is not None and engine().delegation_accepts(
            self, grant, release=profile_release)

    @property
    def release(self):
        sources = {name: hashlib.sha256((_ROOT / name).read_bytes()).hexdigest() for name in _SOURCES}
        for name, expected in self.execution_source_sha256:
            actual = hashlib.sha256((_ROOT / name).read_bytes()).hexdigest()
            if actual != expected:
                raise ValueError("digital execution source differs from host release")
            sources[name] = actual
        # Workers without Desktop support cannot claim an owner's session.
        if CODEX_SESSION in self.capability_ids:
            sources["codex_session_enabled"] = canonical_sha256(CODEX_SESSION)
        return DelegatedWorkReleaseSelector(
            canonical_sha256({"profile": DIGITAL_PROFILE_ID, "grant": self.grant().to_payload()}),
            self.configuration_sha256,
            canonical_sha256({"contract": "EvaDigitalWorkProgram/v4", "sources": sources}),
            self.engine_release_sha256, DIGITAL_OUTPUT_SHA256,
        )

    def build_spec(self, *, source, source_ingress_sha256, grant=None, origin=None, initiative_origin=None, **identity):
        return engine().delegation_spec(
            self, source, source_ingress_sha256, grant, origin, initiative_origin, identity)

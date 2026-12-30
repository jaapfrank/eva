"""Explicit owner-derived public work authority, separate from voice consent.

No default/environment activation: trusted composition must provide all current
voice, provider and resource-budget readers. Model arguments never enter here.
"""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID
from pydantic import Field, model_validator
from eva.bootstrap.household_voice import HouseholdVoicePolicy  # noqa: F401 - native policy types
from eva.application.task_runtime import engine as native_engine
from eva.bootstrap.delegated_work_provider import (  # noqa: F401 - native budget check
    INPUT_PRICE_USD_MICROS_PER_MILLION, OUTPUT_PRICE_USD_MICROS_PER_MILLION,
)
from eva.contracts.base import Version1Contract, Identifier, Sha256, Timestamp
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.delegated_work import DelegatedHouseholdResearchSpec
from eva.contracts.runtime_budget import RuntimeResourceBudget  # noqa: F401 - native policy types


class HouseholdResearchPolicy(Version1Contract):
    contract: Literal["HouseholdResearchPolicy/v1"]
    policy_id: Identifier
    state: Literal["enabled", "revoked"]
    tenant_id: Identifier
    installation_id: Identifier
    household_id: str
    owner_principal_id: UUID
    principal_binding_id: UUID
    household_policy_id: Identifier
    household_policy_sha256: Sha256
    consent_operation_id: Identifier
    devices: dict[str, str] = Field(min_length=1, max_length=64)
    capability: Literal["research.public_sources"]
    result_scope: Literal["originating_household_session"]
    provider_configuration_sha256: Sha256
    resource_budget_sha256: Sha256
    retained_read_spec_sha256: list[Sha256] = Field(default_factory=list, max_length=4096)
    maximum_retention_days: Literal[7] = 7
    effective_at: Timestamp
    expires_at: Timestamp

    @model_validator(mode="after")
    def _lifetime(self):
        if self.effective_at >= self.expires_at:
            raise ValueError("household research policy lifetime invalid")
        return self


class HouseholdResearchAuthority:
    def __init__(
        self,
        *,
        voice_authority,
        policy_loader,
        budget_loader,
        provider_validator,
        profile,
        clock=lambda: datetime.now(UTC).replace(microsecond=0),
        allow_inactive: bool = False,
    ):
        self.voice = voice_authority
        self._policy_loader, self._budget_loader = policy_loader, budget_loader
        self._provider_validator = provider_validator
        self.profile, self.clock = profile, clock
        self._release = profile.release
        self.policy = policy_loader()
        if not isinstance(self.policy, HouseholdResearchPolicy):
            raise TypeError("household research requires an explicit typed policy")
        self.sha256 = canonical_sha256(self.policy.model_dump(mode="json"))
        self.validate_current(allow_inactive=allow_inactive)

    def validate_current(self, *, allow_inactive: bool = False) -> bool:
        if allow_inactive:
            try:
                voice_active = self.voice.validate_current(allow_inactive=True)
            except TypeError:
                self.voice.validate_current()
                voice_active = True
        else:
            self.voice.validate_current()
            voice_active = True
        current = self._policy_loader()
        budget = self._budget_loader()
        self._provider_validator()
        clock = self.clock()
        if clock.tzinfo is None or clock.utcoffset() is None or clock.microsecond:
            raise ValueError("household research clock requires aware whole seconds")
        now = clock.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return native_engine().household_policy_current(self, current, budget, voice_active, now, allow_inactive)

    def validate_device(self, satellite_id, device_id):
        self.validate_current()
        if self.policy.devices.get(satellite_id) != device_id:
            raise ValueError("household research device unavailable")

    def validate_spec(self, spec):
        """Authorize admission and execution only on the current released program."""
        self._validate_spec(spec, require_current_release=True)

    def permits_retained_read(self, spec):
        """Match only operator-registered stored envelopes, never future work."""
        return (isinstance(spec, DelegatedHouseholdResearchSpec)
                and canonical_sha256(spec.to_payload()) in self.policy.retained_read_spec_sha256)

    def validate_read_spec(self, spec):
        """Read retained stored work without authorizing its historical program."""
        self._validate_spec(spec, require_current_release=False)

    def _validate_spec(self, spec, *, require_current_release):
        self.validate_current()
        if not isinstance(spec, DelegatedHouseholdResearchSpec):
            raise ValueError("household work envelope required")
        from eva.adapters.postgres.delegated_work import DelegatedWorkReleaseSelector

        retained_read = (
            not require_current_release
            and self.permits_retained_read(spec)
        )
        release = DelegatedWorkReleaseSelector.from_spec(spec)
        if not require_current_release:
            from dataclasses import replace
            # Stored rows already passed contract, hash and result validation.
            # Only executable source may differ; model, schema and grant pins
            # still match the current authority before any retained data leaves.
            release = replace(release, worker_program_sha256=self._release.worker_program_sha256)
        native_engine().household_research_spec(self, spec, release, retained_read)


def read_household_research_policy(path):
    """Read an explicitly supplied private operator artifact; never infer a grant."""
    from eva.adapters.credentials.runtime_files import read_private_runtime_file_bytes

    return HouseholdResearchPolicy.model_validate_json(
        read_private_runtime_file_bytes(
            str(path), setting_name="household research policy"
        )
    )

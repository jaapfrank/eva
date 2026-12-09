"""Composed `UniversalIntegrationHub` built from modular `< 300` LOC FastMCP domain plugins (#76)."""

from __future__ import annotations

from pathlib import Path
import threading

from eva.application.home_proprioception import PreLlmCredentialVault
from eva.operations.aide2_engine import Aide2SelfEvolutionEngine
from eva.operations.github_issue_bridge import GitHubIssueBridge
from eva.operations.mcp_plugins.atelier_and_missions import AtelierMissionsMixin
from eva.operations.mcp_plugins.browser_tools import BrowserToolsMixin
from eva.operations.mcp_plugins.common import ensure_private_dir
from eva.operations.mcp_plugins.engineering_runner import EngineeringRunnerMixin
from eva.operations.mcp_plugins.extensions_and_pr import ExtensionsAndPrMixin
from eva.operations.mcp_plugins.family_and_memory import FamilyAndMemoryMixin
from eva.operations.mcp_plugins.household_tools import HouseholdToolsMixin
from eva.operations.mcp_plugins.ops_sandbox_tools import OpsSandboxMixin
from eva.operations.mcp_plugins.scheduled_automations import ScheduledAutomationsMixin
from eva.operations.mcp_plugins.task_ledger import TaskLedgerMixin
from eva.operations.mcp_plugins.vault_protocols import VaultProtocolsMixin
from eva.operations.mcp_plugins.vault_services import VaultServicesMixin
from eva.operations.mcp_plugins.vault_transports import VaultTransportsMixin
from eva.operations.wall_dashboard import WallDashboardStore


class UniversalIntegrationHub(
    TaskLedgerMixin,
    VaultServicesMixin,
    VaultProtocolsMixin,
    VaultTransportsMixin,
    HouseholdToolsMixin,
    FamilyAndMemoryMixin,
    BrowserToolsMixin,
    AtelierMissionsMixin,
    EngineeringRunnerMixin,
    OpsSandboxMixin,
    ExtensionsAndPrMixin,
    ScheduledAutomationsMixin,
):
    """Lightweight modular hub wiring Eva's pre-LLM vault, household, browser, and sandbox plugins."""

    def __init__(self, runtime_root: Path) -> None:
        self.runtime_root = Path(runtime_root)
        self.mp_dir = ensure_private_dir(self.runtime_root / "work" / "model-providers")
        self.vault = PreLlmCredentialVault(self.mp_dir)
        self.services_file = self.mp_dir / "vault-services.json"
        self.pending_file = self.mp_dir / "pending-connection.json"
        self.connection_goals_file = self.mp_dir / "connection-goals.json"
        self.capabilities_dir = ensure_private_dir(self.mp_dir / "custom-capabilities")
        self.capability_state_dir = ensure_private_dir(self.mp_dir / "capability-state")
        self.knowledge_bank_file = self.mp_dir / "knowledge-bank.json"
        self.spatial_cards_file = self.mp_dir / "spatial-cards.json"
        self.family_board_file = self.mp_dir / "family-board.json"
        self.creations_dir = ensure_private_dir(self.mp_dir / "creations")
        self.creations_index_file = self.mp_dir / "creations-index.json"
        self.missions_file = self.mp_dir / "autonomous-missions.json"
        self.automations_file = self.mp_dir / "scheduled-automations.json"
        self.browser_profile_dir = ensure_private_dir(self.mp_dir / "chromium-profile")
        self.browser_state_file = self.mp_dir / "browser-live-state.json"
        self.browser_shot_file = self.mp_dir / "browser-live-shot.jpg"
        self.gateways_file = self.mp_dir / "mcp-registered-gateways.json"
        self.skills_index_file = self.mp_dir / "skills-index.json"
        self.task_ledger_file = self.mp_dir / "task-ledger.json"
        self.engineering_dir = ensure_private_dir(self.mp_dir / "engineering-workspace")
        self.aide2 = Aide2SelfEvolutionEngine(runtime_root=self.runtime_root)
        self.github_issues = GitHubIssueBridge(runtime_root=self.runtime_root)
        self.wall_dashboard = WallDashboardStore(self.mp_dir / "wall-dashboard-config.json")
        self._lock = threading.Lock()


__all__ = ["UniversalIntegrationHub"]

"""Embedded Pocket confirmations only use fresh, configured private authority."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from eva.adapters.postgres.operational_timeline import TimelineScope
from eva.adapters.postgres.private_owner import PostgresPrivateOwnerResolver
from eva.application.conversation import ConversationTurn
from eva.application.people_memory_overview import PeopleMemoryOverviewError
from eva.application.telegram_ingress import TelegramPrincipalBinding, TelegramPrincipalBindings
from eva.bootstrap import appliance_mcp_gateway_cli as gateway


@pytest.fixture
def authority(monkeypatch):
    engine = sa.create_engine("postgresql+psycopg://localhost/synthetic")
    owner, binding, tenant, installation = (uuid4() for _ in range(4))

    def account(user=100, principal=owner, binding_id=binding, chats=None):
        return TelegramPrincipalBinding(
            user, str(principal), chats or (str(user),), str(binding_id),
        )

    rows = [account()]
    active = [True]
    resolver = PostgresPrivateOwnerResolver(
        engine, tenant_id=str(tenant), installation_id=str(installation),
        owner=owner, binding=binding, authority_scope=TimelineScope(tenant, installation),
        bindings_loader=lambda: TelegramPrincipalBindings(tuple(rows)),
    )

    def is_active():
        if not active[0]:
            raise PeopleMemoryOverviewError("revoked")
        return True

    monkeypatch.setattr(resolver, "_current_binding", is_active)

    def turn(user=100):
        return ConversationTurn.private(
            str(tenant), str(installation), str(owner), f"telegram:{user}",
            "synthetic-message", "[synthetic confirmation]", "2026-12-05T00:00:00Z",
        )

    return engine, resolver, account, rows, active, turn


def test_private_receipt_requires_exact_telegram_metadata_scope_and_owner(authority):
    _, resolver, _, _, _, turn = authority
    valid = turn()
    binding = resolver.current_private_telegram_owner()
    assert binding
    assert resolver.verify_private_telegram_owner(valid, 100, "100") == binding
    for invalid in (
        replace(valid, tenant_id=str(uuid4())),
        replace(valid, installation_id=str(uuid4())),
        replace(valid, conversation_id="owner-local"),
        ConversationTurn.private(valid.tenant_id, valid.installation_id,
            str(uuid4()), "telegram:100", valid.message_id, valid.text, valid.occurred_at),
        turn(101),
    ):
        assert resolver.verify_private_telegram_owner(invalid, 100, "100") is None
    assert resolver.verify_private_telegram_owner(valid, 100, "-100") is None
    assert resolver.verify_private_telegram_owner(valid, 101, "101") is None
    assert resolver.verify_private_telegram_owner(valid, True, "100") is None


def test_private_receipt_observes_ambiguity_revocation_and_account_change(authority):
    _, resolver, account, rows, active, turn = authority
    original = resolver.current_private_telegram_owner()
    rows[:] = [account(), account(101)]
    assert resolver.current_private_telegram_owner() is None
    assert resolver.verify_private_telegram_owner(turn(), 100, "100") is None
    rows[:] = [account(chats=("-42",))]
    assert resolver.current_private_telegram_owner() is None
    rows[:] = [account(binding_id=uuid4())]
    assert resolver.current_private_telegram_owner() is None
    rows[:] = [account(101)]
    replaced = resolver.current_private_telegram_owner()
    assert replaced and replaced != original
    assert resolver.verify_private_telegram_owner(turn(101), 101, "101") == replaced
    assert resolver.verify_private_telegram_owner(turn(), 100, "100") is None
    active[0] = False
    assert resolver.current_private_telegram_owner() is None
    assert resolver.verify_private_telegram_owner(turn(101), 101, "101") is None


@pytest.mark.parametrize("configured", [False, True])
def test_actual_embedded_lifespan_wires_only_opted_in_pocket(authority, tmp_path, monkeypatch, configured):
    engine, resolver, _, _, _, turn = authority
    monkeypatch.setattr(gateway, "configured_private_owner_resolver", lambda *_a, **_kw: resolver)
    monkeypatch.setattr(gateway, "build_embedded_gateway_server_from_env", lambda: None)
    monkeypatch.setenv("EVA_EMBEDDED_TELEGRAM_ENABLED", "true")
    monkeypatch.delenv("EVA_PRIVATE_POCKET_WIZARD_WORKSPACE", raising=False)
    if configured:
        monkeypatch.setenv("EVA_PRIVATE_POCKET_WIZARD_WORKSPACE", str(tmp_path))
    path = tmp_path / "synthetic-config"
    path.touch()
    monkeypatch.setenv("EVA_TELEGRAM_PAIRING_SECRET_FILE", str(path))
    settings = SimpleNamespace(telegram_bot_token="unused", telegram_principal_bindings_file=str(path),
        background_tenant_id=turn().tenant_id, background_installation_id=turn().installation_id)
    seen = []

    async def skip_network(**kwargs):
        seen.append(kwargs)

    monkeypatch.setattr(gateway, "run_embedded_telegram_ingress", skip_network)
    lifespan = gateway.build_core_embedded_lifespan(engine=engine, runtime=object(),
        settings=settings, catalog_env="")

    async def exercise():
        async with lifespan():
            await asyncio.sleep(0)
            assert len(seen) == 1

    asyncio.run(exercise())
    approval = seen[0]["pocket_approval"]
    if configured:
        assert approval._owner_binding() == resolver.current_private_telegram_owner()
        assert approval._verify_telegram_owner(turn(), 100, "100") == approval._owner_binding()
        assert approval._load_pairing(uuid4()) is None
    else:
        assert approval is None

def test_managed_wizard_loads_the_same_explicit_workspace_without_network(tmp_path, monkeypatch, authority):
    from eva.bootstrap import appliance_wizard_cli as cli

    engine, resolver, _, _, _, turn = authority
    workspace = tmp_path / "existing-nondefault-workspace"
    runtime = tmp_path / "runtime"
    workspace.mkdir()
    runtime.mkdir()
    secret = runtime / "synthetic-secret"
    secret.write_text("postgresql://localhost/synthetic")
    secret.chmod(0o600)
    monkeypatch.setattr(cli, "configured_private_owner_resolver", lambda *_a, **_kw: resolver)
    monkeypatch.setattr(cli.sa, "create_engine", lambda *_a, **_kw: engine)

    def write_env(**changes):
        config = {**{k: str(secret) for k in (
            "EVA_TELEGRAM_BOT_TOKEN_FILE", "EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE",
            "EVA_TELEGRAM_PAIRING_SECRET_FILE", "EVA_DATABASE_DSN_FILE",
        )},
            "EVA_RUNTIME_TENANT_ID": turn().tenant_id,
            "EVA_RUNTIME_INSTALLATION_ID": turn().installation_id,
            **changes,
        }
        (runtime / "runtime.env").write_text("".join(f"{key}={value}\n" for key, value in config.items()))

    monkeypatch.delenv("EVA_PRIVATE_POCKET_WIZARD_WORKSPACE", raising=False)
    write_env()
    assert cli._configured_pocket_browser(workspace, runtime) is None
    with monkeypatch.context() as temporary:
        temporary.setenv("EVA_PRIVATE_POCKET_WIZARD_WORKSPACE", str(workspace))
        assert cli._configured_pocket_browser(workspace, runtime) is not None
        assert cli._configured_pocket_browser(tmp_path / "other", runtime) is None
    assert cli._configured_pocket_browser(workspace, runtime) is None
    write_env(EVA_PRIVATE_POCKET_WIZARD_WORKSPACE=str(workspace))
    assert cli._configured_pocket_browser(workspace, runtime) is not None
    assert cli._configured_pocket_browser(tmp_path / "other", runtime) is None
    write_env(EVA_PRIVATE_POCKET_WIZARD_WORKSPACE=str(workspace), EVA_EMBEDDED_TELEGRAM_ENABLED="false")
    assert cli._configured_pocket_browser(workspace, runtime) is None

"""Owner text -> draft -> Chromium preview -> exact provider request, using test data."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
import json
import os
from pathlib import Path
import socket
import subprocess
from threading import Thread
import time
from typing import cast
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
import uvicorn

from eva.adapters.api.app import MemoryRecallRuntime, create_app
from eva.adapters.api import dashboard_agentmail
from eva.adapters.connectors.agentmail import AgentMailConfig
from eva.adapters.postgres.agentmail_drafts import AgentMailOwner, PostgresAgentMailDrafts
from eva.adapters.postgres.catalog import metadata
from eva.adapters.postgres.operational_timeline import TimelineScope
from eva.application.conversation import ConversationActionCall, ConversationConflict, ConversationTurn, GroundedReply
from eva.providers.agentmail import AgentMailProviderSettings
from eva.providers.agentmail_drafts import AgentMailDraftConversation, DRAFT_ACTION, OwnerAgentMailReview


TOKEN = "fixture-dashboard-token-for-private-loopback"
PATH = "/internal/v1/dashboard/work/mail_review"
INBOX = "eva@example.test"
RECIPIENT = "owner@example.test"
BODY = "Vergadering om drie uur. <b>Letterlijke tekst</b>"
SUBJECT = "Geïsoleerde proef"


def _seed(engine, owner: AgentMailOwner, binding: UUID) -> None:
    people = metadata.tables["eva_core.principals"]
    bindings = metadata.tables["eva_core.principal_bindings"]
    now = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)
    common = dict(tenant_id=UUID(owner.tenant_id), principal_id=UUID(owner.principal_id),
                  revision=1, retention_policy_id="retention:test",
                  retention_until=now + timedelta(days=1), created_at=now, updated_at=now)
    # This fixture uses the real migration and real owner resolver. Only unrelated
    # foreign-key fixture setup is omitted, under the disposable admin test role.
    with engine.begin() as conn:
        for table in (people, bindings):
            conn.exec_driver_sql(f"ALTER TABLE {table.fullname} DISABLE TRIGGER ALL")
        try:
            conn.execute(people.insert().values(
                **common, principal_type="human", status="active", privacy_class="restricted",
            ))
            conn.execute(bindings.insert().values(
                **common, principal_binding_id=binding, provider_id="eva-dashboard",
                channel_id="owner-local", external_subject_sha256=b"1" * 32,
                verification_evidence_id=uuid4(), status="verified", verified_at=now,
            ))
        finally:
            for table in (people, bindings):
                conn.exec_driver_sql(f"ALTER TABLE {table.fullname} ENABLE TRIGGER ALL")


@pytest.fixture
def live(tmp_path, monkeypatch) -> Iterator[tuple[str, str, list, AgentMailDraftConversation, AgentMailOwner]]:
    dsn, proxy = os.getenv("EVA_AGENTMAIL_TEST_DSN"), os.getenv("EVA_AGENTMAIL_TEST_EDGE")
    if not dsn or not proxy:
        pytest.skip("integrated test requires an isolated migrated Postgres and Rust edge binary")
    engine = sa.create_engine(dsn)
    if not engine.url.database or not engine.url.database.startswith("eva2_4b_disposable_"):
        pytest.fail("explicit disposable database required")
    owner = AgentMailOwner(*(str(uuid4()) for _ in range(3)))
    binding = uuid4()
    _seed(engine, owner, binding)
    ledger = PostgresAgentMailDrafts(engine, owner)
    calls = []

    class MailSink(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append((self.path, self.headers["Idempotency-Key"],
                          json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            data = b'{"message_id":"fixture-message","thread_id":"fixture-thread"}'
            rejected = calls[-1][2]["subject"] == "Weigering"
            if rejected:
                data = b'{"name":"MessageRejectedError","code":"message_rejected","message":"suppressed by AgentMail"}'
            self.send_response(403 if rejected else 200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), MailSink) as sink, socket.socket() as core_socket:
        sink_thread = Thread(target=sink.serve_forever, daemon=True); sink_thread.start()
        source = AgentMailConfig(INBOX, "synthetic-token", f"http://127.0.0.1:{sink.server_port}/v0")
        settings = AgentMailProviderSettings(INBOX, "synthetic-token", owner.tenant_id,
                                             owner.installation_id, owner.principal_id)
        draft_tool = AgentMailDraftConversation(ledger, source, settings.authorize_turn)
        # Substitute only AgentMail's external HTTP destination, not owner auth.
        monkeypatch.setattr(dashboard_agentmail, "load_owner_agentmail_review",
                            lambda *args, **kwargs: OwnerAgentMailReview(ledger, source))

        class Runtime:
            _engine = engine
            _dashboard_owner_principal_id = UUID(owner.principal_id)
            _dashboard_principal_binding_id = binding
            _dashboard_authority_scope = TimelineScope(UUID(owner.tenant_id), UUID(owner.installation_id))
            _runtime_tenant_id = owner.tenant_id
            _runtime_installation_id = owner.installation_id

            def dashboard_turn(self, text):
                now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                turn = ConversationTurn.private(owner.tenant_id, owner.installation_id,
                    owner.principal_id, f"dashboard:{binding}", f"dashboard:{uuid4()}", text, now)
                # Synthetic model choice, actual draft port and durable database.
                call = ConversationActionCall("fixture", DRAFT_ACTION,
                                              {"request_quote": text, "subject": SUBJECT, "text": BODY})
                result = draft_tool.execute(turn, call)
                assert result.output["status"] == "draft_ready"
                return turn, GroundedReply(turn.conversation_id, "fixture-response",
                    "E-mailconcept klaar, nog niet verstuurd.", (), now, "synthetic-model")

            def after_response(self, turn, reply):
                pass

        core_socket.bind(("127.0.0.1", 0))
        port = core_socket.getsockname()[1]
        app = create_app(cast(MemoryRecallRuntime, Runtime()), dashboard_access_token=TOKEN)
        core = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning"))
        core_thread = Thread(target=lambda: core.run(sockets=[core_socket]), daemon=True); core_thread.start()
        token_file = tmp_path / "dashboard-token"
        token_file.write_text(TOKEN, encoding="utf-8")
        token_file.chmod(0o600)
        with socket.socket() as ephemeral:
            ephemeral.bind(("127.0.0.1", 0))
            edge_port = ephemeral.getsockname()[1]
        owner_proxy = subprocess.Popen([proxy, "owner-proxy", "--port", str(edge_port),
                                       "--upstream-port", str(port), "--token-file", str(token_file)],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                with socket.socket() as attempt:
                    if core.started and attempt.connect_ex(("127.0.0.1", edge_port)) == 0:
                        break
                time.sleep(.02)
            else:
                pytest.fail("owner proxy or Core did not start")
            yield f"http://127.0.0.1:{edge_port}", f"http://127.0.0.1:{port}", calls, draft_tool, owner
        finally:
            owner_proxy.terminate(); owner_proxy.wait(timeout=5)
            core.should_exit = True; core_thread.join(5)
            sink.shutdown(); sink_thread.join(5)
            engine.dispose()


def test_owner_browser_requires_review_and_submits_once(live, monkeypatch):
    from eva.bootstrap import private_followup
    guest = False
    monkeypatch.setattr(private_followup, "guest_present", lambda: guest)
    # Only the dedicated browser workflow installs Playwright; absence there is an error.
    sync_playwright = import_module("playwright.sync_api").sync_playwright

    edge, core, calls, tool, owner = live
    headers = {"Authorization": f"Bearer {TOKEN}", "Origin": core, "Sec-Fetch-Site": "same-origin"}
    with httpx.Client(trust_env=False) as http:
        assert http.post(core + PATH, headers=headers, json={"operation": "latest"}).status_code == 403
        # The edge can close as soon as it rejects the origin, before consuming a request body.
        with http.stream("POST", edge + PATH, headers={"Origin": "https://not-eva.example.test",
                "Sec-Fetch-Site": "cross-site"}, json={"operation": "latest"}) as denied:
            assert denied.status_code == 403
    unknown = ConversationTurn.private(owner.tenant_id, owner.installation_id, owner.principal_id,
        "voice:unverified", "voice:fixture", "Mail mij", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert not tool.available_for(unknown)
    with pytest.raises(ConversationConflict):
        tool.execute(unknown, ConversationActionCall("fixture", DRAFT_ACTION,
            {"request_quote": "Mail mij", "subject": SUBJECT, "text": BODY}))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("EVA_TEST_CHROMIUM"),
                                     args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = browser.new_page()
        page.goto(edge + "/internal/v1/dashboard")
        page.evaluate("location.assign('/internal/v1/dashboard/conversation')")
        page.get_by_role("heading", name="Praat met Eva").wait_for()
        page.get_by_label("Jouw bericht").fill("Mail mij het afgesproken tijdstip.")
        page.get_by_role("button", name="Verstuur", exact=True).click()
        page.get_by_text("E-mailconcept klaar, nog niet verstuurd.").wait_for()
        assert calls == []
        response_type = dashboard_agentmail.JSONResponse

        def delayed_preview(data, **kwargs):
            nonlocal guest
            result = response_type(data, **kwargs)
            if data.get("text") == BODY:
                guest = True
            return result

        page.evaluate("""() => {
            window.exposed = false;
            new MutationObserver(records => {
              if (records.some(r => Array.from(r.addedNodes).some(n => n.nodeName === 'PRE'))) window.exposed = true;
            }).observe(Array.from(document.querySelectorAll('summary')).find(s => s.textContent === 'Eva’s e-mailconcept').parentNode, {childList:true, subtree:true});
        }""")
        with monkeypatch.context() as patch:
            patch.setattr(dashboard_agentmail, "JSONResponse", delayed_preview)
            with page.expect_response(lambda r: r.url.endswith(PATH) and r.status == 403, timeout=6000):
                page.get_by_text("Eva’s e-mailconcept").click()
        page.wait_for_function("() => !Array.from(document.querySelectorAll('details[open]')).some(d => d.textContent.includes('Eva’s e-mailconcept'))")
        assert not page.evaluate("window.exposed") and not calls
        guest = False
        page.get_by_text("Eva’s e-mailconcept").click()
        page.get_by_text("Van: " + INBOX, exact=True).wait_for()
        assert page.get_by_text(BODY, exact=True).count() == 1
        assert page.get_by_text("Letterlijke tekst", exact=True).count() == 0  # not HTML
        assert page.get_by_text("Onderwerp: " + SUBJECT, exact=True).count() == 1
        guest = True
        page.get_by_text(BODY, exact=True).wait_for(state="detached", timeout=8000)
        assert not calls and not page.locator("details[open]").filter(has_text="Eva’s e-mailconcept").count()
        guest = False
        page.get_by_text("Eva’s e-mailconcept").click()
        page.get_by_text(BODY, exact=True).wait_for()
        page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        assert not page.get_by_text(BODY, exact=True).count()
        page.get_by_text("Eva’s e-mailconcept").click()
        page.get_by_text(BODY, exact=True).wait_for()
        page.get_by_label("Aan (typ je exacte e-mailadres):").fill(RECIPIENT)
        page.get_by_role("button", name="Adres controleren").click()
        page.get_by_text("Aan: " + RECIPIENT, exact=True).wait_for()
        assert calls == []
        with page.expect_response(lambda response: response.url.endswith(PATH) and response.request.post_data_json["operation"] == "approve") as response:
            page.get_by_role("button", name="Bevestigen en versturen").click()
        approve = response.value.request.post_data_json
        assert isinstance(approve, dict)
        page.get_by_text("AgentMail heeft het bericht geaccepteerd. Bezorging is nog niet bevestigd.").wait_for()
        repeat = page.evaluate("payload => fetch('" + PATH + "', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)}).then(r => r.json())", approve)
        assert repeat["state"] == "accepted"
        assert calls == [(f"/v0/inboxes/{INBOX}/messages/send", approve["draft_id"],
                          {"to": [RECIPIENT], "subject": SUBJECT, "text": BODY})]
        browser.close()


def test_stale_review_and_double_claim_do_not_authorize_another_message(live):
    from concurrent.futures import ThreadPoolExecutor

    _, _, captures, tool, owner = live
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    turn = ConversationTurn.private(owner.tenant_id, owner.installation_id,
        owner.principal_id, "dashboard:owner-fixture", "dashboard:second-fixture", "Mail mij", at)
    request = ConversationActionCall("fixture", DRAFT_ACTION,
        {"request_quote": "Mail mij", "subject": SUBJECT, "text": BODY})
    receipt = tool.execute(turn, request)
    review_path = receipt.output["review_path"]
    assert isinstance(review_path, str)
    draft_id = UUID(review_path.rsplit("#eva-email-review-", 1)[1])
    service = OwnerAgentMailReview(tool.ledger, tool.config)
    first = service.select_recipient(draft_id, "old@example.test")
    selected = service.select_recipient(draft_id, RECIPIENT)
    assert service.approve(draft_id, UUID(first["review_id"]))["state"] == "draft"
    assert captures == []

    foreign = PostgresAgentMailDrafts(tool.ledger.engine, AgentMailOwner(
        owner.tenant_id, owner.installation_id, str(uuid4())))
    assert foreign.current(draft_id) is None
    changed = OwnerAgentMailReview(tool.ledger, AgentMailConfig(
        "changed@example.test", "synthetic-token", tool.config.base_url))
    assert changed.approve(draft_id, UUID(selected["review_id"]))["state"] == "unavailable"
    assert captures == []

    checks = iter((True, False))
    blocked = service.approve(draft_id, UUID(selected["review_id"]), still_authorized=lambda: next(checks))
    assert blocked == {"state": "unavailable"} and not captures
    reopened = service.approve(draft_id, UUID(selected["review_id"]))
    assert reopened["state"] == "draft" and reopened["recipient"] is None and reopened["review_id"] is None
    assert reopened["text"] == BODY and not captures
    selected = service.select_recipient(draft_id, RECIPIENT)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: service.approve(draft_id, UUID(selected["review_id"])), range(2)))
    assert all(state["state"] in {"submitting", "accepted"} for state in results)
    assert service.status(draft_id)["state"] == "accepted"
    assert len(captures) == 1
    assert captures[0][2]["to"] == [RECIPIENT]
    row = tool.ledger.current(draft_id)
    assert row is not None and row["body_text"] is None


@pytest.mark.parametrize("scenario", ["lost_response", "changed_recipient", "missing_receipt", "other_receipt",
                                        "reopened", "rejected"])
def test_confirmation_outcome_stays_with_reviewed_draft(live, monkeypatch, scenario):
    """Two private drafts, one deliberate approval and an independent journal read."""
    from eva.bootstrap import private_followup
    monkeypatch.setattr(private_followup, "guest_present", lambda: False)
    edge, _, captures, tool, owner = live
    service = OwnerAgentMailReview(tool.ledger, tool.config)

    def prepare(body):
        at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        turn = ConversationTurn.private(owner.tenant_id, owner.installation_id,
            owner.principal_id, "dashboard:owner-fixture", "dashboard:" + str(uuid4()), "Mail mij", at)
        result = tool.execute(turn, ConversationActionCall("fixture", DRAFT_ACTION,
            {"request_quote": "Mail mij", "subject": "Weigering" if scenario == "rejected" else SUBJECT, "text": body}))
        return UUID(str(result.output["review_path"]).split("#eva-email-review-")[1])

    first = prepare(BODY)
    with import_module("playwright.sync_api").sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("EVA_TEST_CHROMIUM"),
                                     args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = browser.new_page()
        page.set_default_timeout(6500)
        page.goto(edge + "/internal/v1/dashboard/conversation")
        page.get_by_text("Eva’s e-mailconcept").click()
        page.get_by_text(BODY, exact=True).wait_for()
        page.get_by_text("Concept klaar. Controleer eerst het adres. Er is nog niets verstuurd.", exact=True).wait_for()
        page.get_by_label("Aan (typ je exacte e-mailadres):").fill(RECIPIENT)
        page.get_by_role("button", name="Adres controleren").click()
        page.get_by_text("Aan: " + RECIPIENT, exact=True).wait_for()
        confirm = page.get_by_role("button", name="Bevestigen en versturen")
        confirm.wait_for()
        page.get_by_text("Eva wacht op je bevestiging. Controleer het adres en de inhoud.", exact=True).wait_for()
        assert not captures
        if scenario == "changed_recipient":
            service.select_recipient(first, "changed@example.test")
        elif scenario != "rejected":
            # Damage only the response after the real proxy and local HTTP sink handled it.
            page.evaluate("""scenario => {
              const send = window.fetch;
              window.fetch = async (url, init) => {
                const response = await send(url, init);
                if (String(url).endsWith('/mail_review') && JSON.parse(init.body).operation === 'approve') {
                  const result = await response.json();
                  if (scenario === 'missing_receipt') return Response.json({...result, message_id: null});
                  if (scenario === 'other_receipt') return Response.json({...result, draft_id: crypto.randomUUID()});
                  throw new TypeError('simulated lost response');
                }
                return response;
              };
            }""", scenario)
        confirm.click()
        if scenario == "changed_recipient":
            page.get_by_text("Het concept of adres is gewijzigd. Deze bevestiging is vervallen.", exact=True).wait_for()
            assert not confirm.count() and not captures
            assert not page.get_by_text("Aan: changed@example.test", exact=True).count()
            page.get_by_role("button", name="Actueel concept bekijken").click()
            page.get_by_text("Aan: changed@example.test", exact=True).wait_for()
            assert service.status(first)["state"] == "draft" and not captures
        elif scenario == "rejected":
            page.get_by_text("AgentMail blokkeert dit adres.", exact=False).wait_for()
            assert not confirm.count() and len(captures) == 1
            assert service.status(first)["state"] == "cancelled"
            assert "message_id" not in service.status(first)
            assert not page.get_by_text("AgentMail heeft het bericht geaccepteerd.", exact=False).count()
        else:
            status = page.get_by_role("button", name="Status opvragen")
            status.wait_for()
            newer = prepare("Ander concept")
            assert service.latest()["draft_id"] == str(newer)
            if scenario == "reopened":
                page.evaluate("window.dispatchEvent(new Event('pagehide'))")
                assert not status.count()
            with page.expect_request(lambda r: r.url.endswith(PATH)) as request:
                if scenario == "reopened":
                    page.get_by_text("Eva’s e-mailconcept").click()
                else:
                    status.click()
            assert request.value.post_data_json == {"operation": "status", "draft_id": str(first)}
            page.get_by_text("AgentMail heeft het bericht geaccepteerd. Bezorging is nog niet bevestigd.").wait_for()
            assert not page.get_by_text("Ander concept", exact=True).count()
            assert service.status(first)["message_id"] == "fixture-message"
            assert service.status(newer)["state"] == "draft"
            assert captures == [(f"/v0/inboxes/{INBOX}/messages/send", str(first),
                                 {"to": [RECIPIENT], "subject": SUBJECT, "text": BODY})]
        browser.close()

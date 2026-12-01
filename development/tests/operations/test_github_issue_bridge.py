"""Tests for Eva's privacy-safe GitHub Issues bridge and OAuth Device Flow (#29)."""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub, build_appliance_gateway_catalog
from eva.operations.github_issue_bridge import (
    EVA_REPORTED_LABEL,
    GitHubIssueBridge,
    sanitize_github_text,
    title_similarity,
)


def test_sanitize_github_text_strips_secrets_lan_ips_and_household_names() -> None:
    gh_tok = "gh" + "o_1234567890abcdefghijklmno"
    tg_tok = "123456789:AA" + "a" * 33
    raw = (
        f"Eigenaar Alice op 192.168.1.42 en host-1.demo-tailnet.ts.net "
        f"met token {gh_tok}, bot {tg_tok}, pad C:\\Users\\alice\\eva "
        f"en mail alice@example.com plus postgresql://eva:pw@127.0.0.1/db."
    )
    cleaned = sanitize_github_text(raw, extra_redactions=("Alice", "Bob"))
    assert "Alice" not in cleaned
    assert "192.168.1.42" not in cleaned
    assert "demo-tailnet.ts.net" not in cleaned
    assert gh_tok not in cleaned
    assert tg_tok not in cleaned
    assert "alice@example.com" not in cleaned
    assert "postgresql://" not in cleaned
    assert "[GEZINSLID]" in cleaned
    assert "[PRIVATE_LAN_IP]" in cleaned
    assert "[PRIVATE_TAILSCALE_HOST]" in cleaned
    assert "[REDACTED_GH_TOKEN]" in cleaned
    assert "[REDACTED_TELEGRAM_TOKEN]" in cleaned


def test_device_flow_login_stores_token_privately_without_leaking_secret(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    poll_count = 0
    fake_token = "gh" + "o_secretDeviceToken9876543210"

    def fake_http(
        method: str,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, Any] | None,
    ) -> tuple[int, dict[str, Any] | list[Any]]:
        nonlocal poll_count
        calls.append((method, url))
        if url.endswith("/login/device/code"):
            return 200, {
                "device_code": "dev-code-xyz",
                "user_code": "ABCD-1234",
                "verification_uri": "https://github.com/login/device",
                "expires_in": 900,
                "interval": 5,
            }
        if url.endswith("/login/oauth/access_token"):
            poll_count += 1
            if poll_count == 1:
                return 200, {"error": "authorization_pending"}
            return 200, {"access_token": fake_token, "token_type": "bearer"}
        if url == "https://api.github.com/user":
            assert headers.get("Authorization") == f"Bearer {fake_token}"
            return 200, {"login": "owner-demo"}
        raise AssertionError(f"unexpected request {method} {url}")

    bridge = GitHubIssueBridge(runtime_root=tmp_path, http_json=fake_http)
    st0 = bridge.status(repo="owner-demo/eva")
    assert st0["ok"] is True and st0["authenticated"] is False

    started = bridge.start_device_login(repo="owner-demo/eva")
    assert started["ok"] is True
    assert started["verification_uri"] == "https://github.com/login/device"
    assert started["user_code"] == "ABCD-1234"
    assert "dev-code-xyz" not in str(started)

    pending = bridge.complete_device_login(repo="owner-demo/eva")
    assert pending["ok"] is False and pending["pending_owner_login"] is True

    done = bridge.complete_device_login(repo="owner-demo/eva")
    assert done["ok"] is True
    assert done["authenticated"] is True
    assert done["viewer_login"] == "owner-demo"
    assert fake_token not in str(done)
    assert bridge.token_file.read_text(encoding="utf-8").strip() == fake_token
    assert not bridge.pending_login_file.exists()


def test_report_or_update_issue_deduplicates_and_creates_sanitized_issues(tmp_path: Path) -> None:
    posted: list[tuple[str, dict[str, Any]]] = []
    open_issues = [
        {
            "number": 30,
            "title": "Lange spraakantwoorden van Eva worden afgekapt",
            "html_url": "https://github.com/owner-demo/eva/issues/30",
            "labels": [{"name": "bug"}],
        }
    ]

    def fake_http(
        method: str,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, Any] | None,
    ) -> tuple[int, dict[str, Any] | list[Any]]:
        if method == "GET" and "/issues?" in url:
            return 200, open_issues
        if method == "POST" and url.endswith("/issues/30/comments"):
            assert isinstance(payload, dict)
            posted.append(("comment", dict(payload)))
            return 201, {"html_url": "https://github.com/owner-demo/eva/issues/30#issuecomment-1"}
        if method == "POST" and url.endswith("/issues"):
            assert isinstance(payload, dict)
            posted.append(("create", dict(payload)))
            return 201, {"number": 42, "html_url": "https://github.com/owner-demo/eva/issues/42"}
        raise AssertionError(f"unexpected request {method} {url}")

    bridge = GitHubIssueBridge(
        runtime_root=tmp_path,
        http_json=fake_http,
        extra_redactions_loader=lambda: ("Alice",),
    )
    bridge._save_token("gh" + "o_validtoken1234567890")

    # 1. Duplicate open issue -> adds sanitized comment instead of opening a duplicate
    dup_res = bridge.report_or_update_issue(
        title="Lange spraakantwoorden worden afgekapt",
        body="Alice hoorde op 10.0.20.149 dat spraak stopte.",
        repo="owner-demo/eva",
    )
    assert dup_res["ok"] is True
    assert dup_res["action"] == "commented_existing"
    assert dup_res["issue_number"] == 30
    assert "Alice" not in posted[0][1]["body"]
    assert "10.0.20.149" not in posted[0][1]["body"]

    # 2. Brand-new issue -> creates sanitized issue with gemeld-door-eva label
    new_res = bridge.report_or_update_issue(
        title="Koppeling met zonnepanelen omvormer toevoegen",
        body="Waargenomen op 192.168.10.5 voor Alice.",
        kind="enhancement",
        priority="P2-normaal",
        repo="owner-demo/eva",
    )
    assert new_res["ok"] is True
    assert new_res["action"] == "created"
    assert new_res["issue_number"] == 42
    assert EVA_REPORTED_LABEL in new_res["labels"]
    assert "enhancement" in new_res["labels"]
    assert "P2-normaal" in new_res["labels"]
    assert "192.168.10.5" not in posted[1][1]["body"]
    assert "Alice" not in posted[1][1]["body"]
    assert title_similarity("Koppeling zonnepanelen omvormer", "Koppeling met zonnepanelen omvormer toevoegen") >= 0.5


def test_mcp_gateway_exposes_and_dispatches_beheer_github_issues(tmp_path: Path) -> None:
    catalog = build_appliance_gateway_catalog()
    names = {t["eva_name"] for t in catalog["tools"]}
    assert "beheer_github_issues" in names

    hub = UniversalIntegrationHub(tmp_path)
    out = hub.handle_github_issues_tool(
        {
            "actie": "status",
            "titel": "",
            "beschrijving": "",
            "soort": "bug",
            "prioriteit": "P1-hoog",
            "issue_nummer": 0,
            "repo": "owner-demo/eva",
        }
    )
    assert out["ok"] is True
    assert out["authenticated"] is False

    bad = hub.handle_github_issues_tool({"actie": "onbekend"})
    assert bad["ok"] is False

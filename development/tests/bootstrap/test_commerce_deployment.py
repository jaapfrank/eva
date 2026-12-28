"""Retired sales routes must not require payment secrets at deployment."""
from pathlib import Path


def test_appliance_no_longer_instructs_owners_to_mount_unused_payment_secrets():
    root = Path(__file__).resolve().parents[3] / "deploy" / "living-core"
    assert not (root / "commerce-stripe.compose.yml").exists()
    assert "EVA_STRIPE_" not in (root / "runtime.env.example").read_text(encoding="utf-8")

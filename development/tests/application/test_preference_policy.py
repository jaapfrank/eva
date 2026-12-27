"""Cross-check every combination of feedback gates against Lean-generated vectors."""
import json
from pathlib import Path

from eva.application.preference_feedback import reuse_allowed


def test_preference_reuse_matches_lean_policy():
    # CI regenerates this file with lake exe eva-policy-vectors and checks its bytes.
    golden = Path(__file__).resolve().parents[3] / "native/eva-policy-lean/golden_vectors.json"
    cases = json.loads(golden.read_text(encoding="utf-8"))["preference_vectors"]
    assert [row["accepted_count"] for row in cases] == [0, 1, 2, 3, 64]
    for row in cases:
        for mask in range(1 << 7):
            actual = reuse_allowed(
                private=bool(mask & 1),
                same_person=bool(mask & 2),
                same_goal=bool(mask & 4),
                sources_current=bool(mask & 8),
                temporary=bool(mask & 16),
                withdrawn=bool(mask & 32),
                rejected=bool(mask & 64),
                accepted_count=row["accepted_count"],
            )
            assert actual is (mask in row["allowed_masks"]), (row["accepted_count"], mask)

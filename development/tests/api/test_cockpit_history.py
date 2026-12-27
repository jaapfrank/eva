"""Reopen the original cockpit claims without silently rebinding them to today's code."""
import hashlib
import json
from pathlib import Path
import re
import subprocess


ROOT = Path(__file__).resolve().parents[3]
INDEX = ROOT / "deploy/release/eva-cockpit-evidence-index-v1.json"


def test_original_cockpit_sources_and_claims_are_preserved():
    entries = json.loads(INDEX.read_bytes())["entries"]
    # Original 6dc2f63b claim IDs, states, summaries and all 232 source digests.
    claims = [[e["claimId"], e["claimState"], e["claimSummary"],
               sorted(item["sha256"] for item in e["sources"] + e.get("historicalSources", []))]
              for e in entries]
    assert hashlib.sha256(json.dumps(claims, ensure_ascii=False).encode()).hexdigest() == (
        "310846d788a24a9e3cd3d0ab224614bf39b04706f95e45881eb9331fbf4f20ad")
    # Source exports and shallow CI checkouts have no ancestor objects.
    full = (ROOT / ".git").exists() and subprocess.check_output(
        ["git", "rev-parse", "--is-shallow-repository"], cwd=ROOT).strip() == b"false"
    for entry in entries:
        for source in entry.get("historicalSources", []):
            match = re.fullmatch(r"https://github\.com/jaapfrank/eva/blob/([0-9a-f]{40})/([\w./-]+)",
                                 source["url"])
            assert match and not {"", ".", ".."}.intersection(match[2].split("/"))
            if full:
                original = subprocess.check_output(["git", "cat-file", "blob", f"{match[1]}:{match[2]}"], cwd=ROOT)
                assert hashlib.sha256(original).hexdigest() == source["sha256"], source["url"]

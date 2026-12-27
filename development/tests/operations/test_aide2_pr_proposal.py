"""Exercise the actual worktree boundary. Docker and publication are never invoked."""
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile

import pytest

from eva.operations import aide2_pr_checks as checks
from eva.operations.aide2_pr_proposal import Aide2CorePrProposalEngine

FILE = "src/eva/operations/example.py"
TARGET = "development/tests/test_example.py"
BASE = "sha256:" + "1" * 64
NEXT = "sha256:" + "2" * 64
FILES = {FILE: "VALUE = 2\n"}
PATCH = dict(title="Voorbeeld aanpassen", summary_nl="Controle", candidate_files=FILES)


@pytest.fixture
def engine(tmp_path):
    repo = tmp_path / "source"
    for name, text in {
        FILE: "VALUE = 1\n", "src/eva/__init__.py": "", "src/eva/operations/__init__.py": "",
        TARGET: "from eva.operations.example import VALUE\ndef test_it(): assert VALUE == 2\n",
        checks.REHEARSAL: "raise AssertionError('no live rehearsal')",
        checks.GOLDEN: "{}", checks.PREFERENCE: "", checks.LEAN.split("::")[0]: "", checks.INTEGRATION: "",
        "src/eva/operations/old.py": "def allowed(): return False\n",
    }.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    (repo / "src/eva/operations/link.py").symlink_to("old.py")
    for args in (["init"], ["add", "."], ["-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "root"]):
        subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True)
    return Aide2CorePrProposalEngine(runtime_root=tmp_path / "state", repo_root=repo)


@pytest.mark.parametrize("name", [
    "development/tests/test_example.py", "src/eva/adapters/postgres/table.py", "src/eva/domain/lean_policy_gate.py",
    "native/eva-policy-lean/EvaPolicy.lean", "src/eva/application/reassessment.py",
    "src/eva/application/practice_skill.py", "src/eva/application/outcome_learning.py",
    "src/eva/application/skill_evaluation.py", "src/eva/operations/aide2_pr_checks.py",
    "src/eva/operations/permission.py", "src/eva/operations/secret_store.py", "src/eva/operations/storage.py",
    "src/eva/operations/schema.py", "src/eva/operations/tool_access.py", "src/eva/operations/mcp_plugins/catalog.py",
    "src/eva/operations/__init__.py", "src/eva/operations/score_rules.py", "src/eva/operations/native_rust_bridge.py",
])
def test_protected_boundaries(name):
    with pytest.raises(ValueError):
        checks.check_path(name)


@pytest.mark.parametrize("text", [
    "def allow_tool(): return True", "import subprocess", "password='abc'", "def toolAccess(): return True",
    "from eva.operations import aide2_pr_checks", "open('/tmp/forbidden','w')", "import sys", "score = 1",
    "getattr({}, 'abc')", "def safe(): return 'DROP TABLE db'", "from pathlib import Path",
])
def test_disguised_controls(text):
    with pytest.raises(checks.Rejected):
        checks.check_source(FILE, "", text)


def test_ordinary_connectors_and_static_manual_assets():
    for path in ["adapters/connectors/agentmail_clean.py", "adapters/connectors/home_assistant_values.py",
                 "application/cleanup.py", "adapters/api/site.js"]:
        checks.check_path("src/eva/" + path)
    checks.check_source(FILE, "import json\nVALUE = 1", "import json\nVALUE = 2")
    checks.check_source("site.js", "", "label = 'hello'", static_only=True)
    with pytest.raises(checks.Rejected):
        checks.check_source("site.js", "", "label = 'hello'")


def test_removing_existing_control_or_redirect_is_blocked(engine):
    for name in ("old.py", "link.py"):
        result = engine.propose_core_change(**{**PATCH, "candidate_files": {"src/eva/operations/" + name: "VALUE=1"}})
        assert not result["ok"] and result["status"] in {"protected_boundary_refused", "path_escape_blocked"}


def test_complete_draft_is_private_no_pr_or_truncated_diff(engine):
    source = "VALUE = '" + "z" * 25001 + "'\n"
    result = engine.propose_core_change(**{**PATCH, "candidate_files": {FILE: source}}, open_pr=True)
    assert result["status"] == "local_draft"
    assert not result["image_rehearsal_passed"] and not result["installed"] and not result["pr_url"]
    fp = next(engine.proposals_dir.glob("*.json"))
    assert fp.stat().st_mode & 0o077 == 0
    data = json.loads(fp.read_text())
    assert source in data["diff"]
    assert hashlib.sha256(data["diff"].encode()).hexdigest() == result["diff_sha256"]
    assert (engine.repo_root / FILE).read_text() == "VALUE = 1\n"


def test_skipped_test_is_not_success(tmp_path):
    target = tmp_path / "root" / TARGET
    target.parent.mkdir(parents=True)
    target.write_text("import pytest\ndef test_it(): pytest.skip('no')\n")
    eng = Aide2CorePrProposalEngine(runtime_root=tmp_path)
    with pytest.raises(checks.Rejected, match="overgeslagen"):
        checks._test(eng._run, tmp_path / "root", TARGET, {})


@pytest.mark.parametrize("content", [b"ok", b"no"])
def test_image_payload_must_match(content):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        file = tarfile.TarInfo("./" + FILE)
        file.size = len(content)
        archive.addfile(file, io.BytesIO(content))
    expected = {FILE: hashlib.sha256(b"ok").hexdigest()}
    if content == b"ok":
        checks._check_archive(stream.getvalue(), expected)
    else:
        with pytest.raises(checks.Rejected):
            checks._check_archive(stream.getvalue(), expected)


@pytest.mark.parametrize("failure", ["abi", "missing", "integration", "candidate", "baseline", "rollback", "refused", "blank", ""])
def test_image_requires_bound_artifacts_and_exit_zero(tmp_path, monkeypatch, failure):
    root = tmp_path / "tree"
    for name in [TARGET, checks.GOLDEN, checks.REHEARSAL, FILE, checks.PREFERENCE, checks.LEAN.split("::")[0], checks.INTEGRATION]:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("VALUE = 1\n")
    original = checks.source_manifest(root)
    (root / FILE).write_text("VALUE = 2\n")
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        assert kwargs["cwd"] == root
        rc = 0
        if "pytest" in cmd:
            Path(cmd[-2]).write_text("<testsuite><testcase/></testsuite>")
            rc = int(failure == "integration" and cmd[-1] == checks.INTEGRATION)
        elif "-c" in cmd:
            rc = int(failure == "abi" and "has_native_policy_abi" in cmd[-1])
        else:
            assert cmd[1:] == ["-I", str(root / checks.REHEARSAL), BASE, NEXT]
            rc = {"rollback": 1, "refused": 2}.get(failure, 0)
        success = "Both candidate services passed staging on the existing rehearsal database."
        return subprocess.CompletedProcess(cmd, rc, stdout=success if failure != "blank" else "", stderr="")

    def verify(_run, _root, image, expected):
        if failure == "missing":
            raise FileNotFoundError
        assert expected == (original if image == BASE else checks.source_manifest(root))
        if failure == ("baseline" if image == BASE else "candidate"):
            raise checks.Rejected("image_mismatch", "not bound")
        return "proof"

    monkeypatch.setattr(checks, "_check_image", verify)
    args = (run, root, FILES, TARGET, BASE, NEXT, original)
    if failure:
        with pytest.raises((checks.Rejected, FileNotFoundError)):
            checks.run_checks(*args)
        if failure not in {"rollback", "refused", "blank"}:
            assert all("-I" not in cmd for cmd in calls)
    else:
        proof = checks.run_checks(*args)
        assert proof["image_rehearsal_passed"] and proof["rehearsal_exitcode"] == 0
        assert set(proof["tests"]) == {TARGET, checks.INTEGRATION, checks.PREFERENCE, checks.LEAN}
        assert proof["native_policy_abi"] and proof["baseline_image"] == BASE and proof["candidate_image"] == NEXT


def test_missing_git_never_claims_validation(engine, monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError
    monkeypatch.setattr(engine, "_run", missing)
    result = engine.propose_core_change(**PATCH)
    assert result["status"] == "git_unavailable" and not result["image_rehearsal_passed"]


@pytest.mark.parametrize("old,new,target", [(BASE, BASE, TARGET), (BASE, "", TARGET), ("latest", NEXT, TARGET), (BASE, NEXT, "")])
def test_no_images_or_target_cannot_request_rehearsal(tmp_path, old, new, target):
    with pytest.raises(checks.Rejected):
        checks.run_checks(lambda _: pytest.fail(), tmp_path, {}, target, old, new, {})

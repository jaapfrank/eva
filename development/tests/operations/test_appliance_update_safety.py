from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest

from eva.operations.appliance_update_git import ApplianceSourceUpdateError, update_checkout

ROOT = Path(__file__).resolve().parents[3]
UPDATER = ROOT / "deploy/appliance/update-eva.sh"
WINDOWS_UPDATER = ROOT / "deploy/appliance/update-eva-wsl.ps1"


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture(autouse=True)
def staged_release_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    # Synthetic Git commits are intentionally not in the real Eva repository.
    monkeypatch.setattr("eva.operations.appliance_update_git.require_green_release", lambda _sha: 123)


@pytest.fixture
def update_repo(tmp_path: Path) -> tuple[Path, Path, str, str]:
    remote = tmp_path / "origin"
    remote.mkdir()
    git(remote, "init", "-b", "main")
    for option, value in [("user.name", "Eva fixture"), ("user.email", "fixture@example.invalid")]:
        git(remote, "config", option, value)
    (remote / "tracked.txt").write_text("one\n")
    (remote / ".gitignore").write_text("runtime.env\n")
    git(remote, "add", ".")
    git(remote, "commit", "-m", "one")
    repo = tmp_path / "working"
    git(tmp_path, "clone", "--quiet", str(remote), str(repo))
    first = git(repo, "rev-parse", "HEAD")
    (remote / "tracked.txt").write_text("two\n")
    git(remote, "commit", "-am", "two")
    return repo, remote, first, git(remote, "rev-parse", "HEAD")


def preflight(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(UPDATER), "--check-source-only", str(repo)], text=True, capture_output=True, check=False,
    )


def test_shell_and_python_allow_clean_fast_forward(update_repo: tuple[Path, Path, str, str]) -> None:
    repo, _, first, latest = update_repo
    assert preflight(repo).returncode == 0
    assert git(repo, "rev-parse", "HEAD") == first
    (repo / "runtime.env").write_text("local ignored fixture\n")
    before, after = update_checkout(repo, repo / "missing-helper")
    assert first.startswith(before) and latest.startswith(after)
    assert (repo / "runtime.env").read_text() == "local ignored fixture\n"


@pytest.mark.parametrize("kind", ["tracked", "untracked", "diverged", "other-branch"])
def test_linux_and_wizard_keep_local_work(
    update_repo: tuple[Path, Path, str, str], kind: str,
) -> None:
    repo, _, _, _ = update_repo
    if kind == "tracked":
        (repo / "tracked.txt").write_text("owner edits")
    elif kind == "untracked":
        (repo / "local-note").write_text("new owner file")
    elif kind == "diverged":
        (repo / "tracked.txt").write_text("other history")
        git(repo, "-c", "user.name=Test", "-c", "user.email=t@example.invalid", "commit", "-am", "diverge")
    else:
        git(repo, "checkout", "-b", "dev")
    before = (git(repo, "rev-parse", "HEAD"), git(repo, "status", "--porcelain"))
    assert preflight(repo).returncode != 0
    with pytest.raises(ApplianceSourceUpdateError):
        update_checkout(repo, repo / "missing-helper")
    assert (git(repo, "rev-parse", "HEAD"), git(repo, "status", "--porcelain")) == before


def test_git_wont_overwrite_ignored_owned_file(update_repo: tuple[Path, Path, str, str]) -> None:
    repo, remote, first, _ = update_repo
    (repo / "runtime.env").write_text("local fixture\n")
    (remote / "runtime.env").write_text("unexpected committed file\n")
    git(remote, "add", "-f", "runtime.env")
    git(remote, "commit", "-m", "introduce ignored path")
    with pytest.raises(ApplianceSourceUpdateError):
        update_checkout(repo, repo / "missing-helper")
    assert git(repo, "rev-parse", "HEAD") == first
    assert (repo / "runtime.env").read_text() == "local fixture\n"


def test_aborted_helper_cannot_trigger_alternative_update(
    update_repo: tuple[Path, Path, str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _, first, _ = update_repo
    helper = tmp_path / "installed"
    helper.write_text("# EVA_SAFE_FAST_FORWARD_V3\n")
    real = subprocess.run
    attempts: list[str] = []

    def fixture_runner(cmd: list[str], **kwargs):
        if cmd[0] == "sudo":
            attempts.append(cmd[2])
            return subprocess.CompletedProcess(cmd, 3, "", "test-only failure")
        return real(cmd, **kwargs)

    monkeypatch.setattr("eva.operations.appliance_update_git.subprocess.run", fixture_runner)
    with pytest.raises(ApplianceSourceUpdateError, match="geen alternatieve update"):
        update_checkout(repo, helper)
    assert attempts == [str(helper)]
    assert git(repo, "rev-parse", "HEAD") == first


def test_legacy_helper_does_not_run(update_repo: tuple[Path, Path, str, str], tmp_path: Path) -> None:
    repo, _, first, _ = update_repo
    helper = tmp_path / "legacy"
    helper.write_text("# old script, not safe to invoke\n")
    with pytest.raises(ApplianceSourceUpdateError, match="nog geen controle op geteste GitHub-versies"):
        update_checkout(repo, helper)
    assert git(repo, "rev-parse", "HEAD") == first


def test_readiness_requires_usable_core_and_exact_wizard_success(tmp_path: Path) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    actual_curl = shutil.which("curl")
    assert actual_curl
    fixture = {"/healthz": 200, "/readyz": 503, "/pair": 200}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            code = fixture.get(self.path, 404)
            self.send_response(code)
            if code == 302:
                self.send_header("Location", "/healthz")
            self.end_headers()

        def log_message(self, _format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # Use real curl and HTTP results; only remap the fixed ports to a
            # disposable loopback fixture so an installed runtime is never touched.
            curl = tmp_path / "curl"
            curl.write_text("""#!/bin/bash
args=("$@")
args[$(($# - 1))]="http://127.0.0.1:$FIXTURE_PORT/${args[-1]##*/}"
exec "$ACTUAL_CURL" "${args[@]}"
""")
            curl.chmod(0o755)
            for core, wizard, expected in [(503, 200, 1), (200, 503, 1), (302, 200, 1),
                                            (200, 302, 1), (200, 204, 1), (200, 200, 0)]:
                fixture.update({"/readyz": core, "/pair": wizard})
                result = subprocess.run(
                    ["bash", str(UPDATER), "--check-readiness-only"],
                    capture_output=True, check=False,
                    env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
                         "ACTUAL_CURL": actual_curl, "FIXTURE_PORT": str(server.server_port)},
                )
                assert result.returncode == expected, (core, wizard, result.stderr)
        finally:
            server.shutdown()
            thread.join(timeout=3)


def test_powershell_preview_preserves_clean_and_dirty_checkouts(
    update_repo: tuple[Path, Path, str, str],
) -> None:
    pwsh = shutil.which("pwsh")
    if pwsh is None:
        pytest.skip("PowerShell Core is not installed")
    repo, _, first, _ = update_repo
    copied = repo / "deploy/appliance/update-eva-wsl.ps1"
    copied.parent.mkdir(parents=True)
    # Test the real script, without calling any WSL/service functions.
    (repo / ".git/info/exclude").write_text("deploy/appliance/update-eva-wsl.ps1\n")
    shutil.copyfile(WINDOWS_UPDATER, copied)
    command = [pwsh, "-NoProfile", "-File", str(copied), "-CheckSourceOnly"]
    clean = subprocess.run(command, capture_output=True, text=True, check=False)
    assert clean.returncode == 0, clean.stderr
    (repo / "tracked.txt").write_text("owner work")
    dirty = subprocess.run(command, capture_output=True, text=True, check=False)
    assert dirty.returncode != 0
    assert "Lokale wijzigingen" in dirty.stderr
    assert git(repo, "rev-parse", "HEAD") == first
    assert (repo / "tracked.txt").read_text() == "owner work"


def test_legacy_archive_keeps_its_files_and_no_git_is_created(tmp_path: Path) -> None:
    marker = tmp_path / "existing-file"
    marker.write_text("owner installation")
    result = preflight(tmp_path)
    assert result.returncode != 0
    assert (not (tmp_path / ".git").exists()) and marker.read_text() == "owner installation"


def test_fast_forward_does_not_run_repository_hooks(
    update_repo: tuple[Path, Path, str, str],
) -> None:
    repo, _, _, latest = update_repo
    hook = repo / ".git/hooks/post-merge"
    hook.write_text("#!/bin/sh\nprintf invoked > hook-ran\n")
    hook.chmod(0o755)
    update_checkout(repo, repo / "missing-helper")
    assert git(repo, "rev-parse", "HEAD") == latest
    assert not (repo / "hook-ran").exists()


def test_pending_release_preserves_checkout_and_private_file(
    update_repo: tuple[Path, Path, str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eva.operations.appliance_release_evidence import ReleaseEvidenceError

    repo, _, first, latest = update_repo
    (repo / "runtime.env").write_text("local ignored fixture\n")
    attempts: list[str] = []

    def pending(sha: str) -> int:
        attempts.append(sha)
        raise ReleaseEvidenceError("De GitHub-test is nog niet groen.")

    monkeypatch.setattr("eva.operations.appliance_update_git.require_green_release", pending)
    with pytest.raises(ApplianceSourceUpdateError, match="nog niet groen"):
        update_checkout(repo, repo / "missing-helper")
    assert attempts == [latest]
    assert git(repo, "rev-parse", "HEAD") == first
    assert (repo / "runtime.env").read_text() == "local ignored fixture\n"


def test_unverified_reactivation_leaves_same_version_intact(
    update_repo: tuple[Path, Path, str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eva.operations.appliance_release_evidence import ReleaseEvidenceError

    repo, _, _, latest = update_repo
    git(repo, "fetch", "origin", "main")
    git(repo, "merge", "--ff-only", "origin/main")

    def unavailable(sha: str) -> int:
        assert sha == latest
        raise ReleaseEvidenceError("GitHub-testcontrole niet bereikbaar.")

    monkeypatch.setattr("eva.operations.appliance_update_git.require_green_release", unavailable)
    with pytest.raises(ApplianceSourceUpdateError, match="niet bereikbaar"):
        update_checkout(repo, repo / "missing-helper")
    assert git(repo, "rev-parse", "HEAD") == latest


def test_windows_pending_test_does_not_enter_wsl_or_change_head(
    update_repo: tuple[Path, Path, str, str], tmp_path: Path,
) -> None:
    pwsh = shutil.which("pwsh")
    if pwsh is None:
        pytest.skip("PowerShell Core is not installed")
    repo, _, first, latest = update_repo
    copied = repo / "deploy/appliance/update-eva-wsl.ps1"
    copied.parent.mkdir(parents=True)
    (repo / ".git/info/exclude").write_text("deploy/appliance/update-eva-wsl.ps1\n")
    shutil.copyfile(WINDOWS_UPDATER, copied)
    script = tmp_path / "pending.ps1"
    script.write_text('''
param([string]$Updater, [string]$Sha)
function global:Invoke-RestMethod {
  param($Uri, $Method, [switch]$UseBasicParsing, $MaximumRedirection, $TimeoutSec, $Headers)
  if ($Uri -notlike "*head_sha=$Sha*") { throw "unexpected test endpoint" }
  @{workflow_runs = @(@{
    id=1001; run_number=10; run_attempt=1; workflow_id=437066570;
    head_sha=$Sha; head_branch="main"; event="push";
    repository=@{id=1324970870}; head_repository=@{id=1324970870};
    status="in_progress"; conclusion=$null
  })}
}
& $Updater
''')
    result = subprocess.run(
        [pwsh, "-NoProfile", "-File", str(script), str(copied), latest],
        text=True, capture_output=True, check=False,
    )
    assert result.returncode != 0 and "nog niet groen" in result.stderr
    assert git(repo, "rev-parse", "HEAD") == first
    assert "WSL2 wakker" not in result.stdout


def test_wizard_without_managed_updater_does_not_apply_checkout(
    update_repo: tuple[Path, Path, str, str],
) -> None:
    repo, _, first, _ = update_repo
    with pytest.raises(ApplianceSourceUpdateError, match="beheerde Eva-updater ontbreekt"):
        update_checkout(repo, repo / "missing", require_managed=True)
    assert git(repo, "rev-parse", "HEAD") == first


def updater_function(marker: str) -> str:
    source = UPDATER.read_text()
    return source.split(f"# EVA_{marker}_BEGIN\n", 1)[1].split(f"# EVA_{marker}_END\n", 1)[0]


def test_appliance_lock_serializes_independent_update_attempts(tmp_path: Path) -> None:
    definition = updater_function("UPDATE_LOCK")
    lock = tmp_path / "install.lock"
    first = subprocess.Popen(
        ["bash", "-ec", definition + 'acquire_appliance_update_lock "$1"; echo held; read -r release',
         "test", str(lock)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert first.stdout is not None and first.stdout.readline().strip() == "held"
        candidate = ["bash", "-ec", definition + 'acquire_appliance_update_lock "$1"', "test", str(lock)]
        assert subprocess.run(candidate, check=False).returncode != 0
    finally:
        first.communicate("release\n", timeout=5)
    assert first.returncode == 0
    assert subprocess.run(candidate, check=False).returncode == 0


def test_ready_stamp_preserves_previous_known_healthy_and_does_not_follow_links(tmp_path: Path) -> None:
    definition = updater_function("READY_STAMP")
    healthy = tmp_path / "last-runtime-verified-commit.txt"
    synced = tmp_path / "last-synced-commit.txt"
    healthy.write_text("a" * 40 + "\n")
    other = tmp_path / "other-file"
    other.write_text("keep this")
    synced.symlink_to(other)
    sha = "b" * 40

    def write(artifact: str, candidate: str) -> int:
        return subprocess.run(
            ["bash", "-ec", definition + 'write_appliance_ready_stamp "$1" "$2" "$3"',
             "test", str(tmp_path), candidate, artifact],
            check=False,
        ).returncode

    assert write(synced.name, sha) == 0
    assert not synced.is_symlink() and synced.read_text() == sha + "\n"
    assert healthy.read_text() == "a" * 40 + "\n"
    assert other.read_text() == "keep this"
    assert write(healthy.name, "not-a-commit") != 0
    assert write("../outside", sha) != 0
    assert write(healthy.name, sha) == 0 and healthy.read_text() == sha + "\n"


def test_required_restart_failure_cannot_mark_update_healthy(tmp_path: Path) -> None:
    definition = updater_function("REQUIRED_RESTART")
    systemctl = tmp_path / "systemctl"
    systemctl.write_text("""#!/bin/bash
[ "$1" = restart ] && [ "$2" = eva2-local-core.service ] && [ "$RESTART_FIXTURE" = 1 ]
""")
    systemctl.chmod(0o755)
    cmd = ["bash", "-ec", definition + 'required_restart eva2-local-core.service; echo ready']
    for result in (0, 1):
        proc = subprocess.run(
            cmd, capture_output=True, text=True, check=False,
            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "RESTART_FIXTURE": str(result)},
        )
        assert (proc.returncode == 0) == bool(result)
        assert ("ready" in proc.stdout) == bool(result)


@pytest.mark.parametrize(("core", "wizard", "deferred", "expect_sync", "expect_full"), [
    ("candidate", "candidate", 0, True, True),
    ("candidate", "previous", 0, False, False),
    ("previous", "candidate", 0, False, False),
    ("not-ready", "candidate", 0, False, False),
    ("not-ready", "candidate", 1, False, False),
    ("missing", "candidate", 0, False, False),
    ("candidate", "bad-sha", 0, False, False),
    ("candidate", "redirect", 0, False, False),
    ("candidate", "missing", 0, False, False),
    ("candidate", "missing", 1, True, False),
    ("candidate", "offline", 1, False, False),
    ("previous", "candidate", 1, False, False),
])
def test_stamp_requires_exact_versions(
    tmp_path: Path, core: str, wizard: str, deferred: int, expect_sync: bool, expect_full: bool,
) -> None:
    definition = "".join(updater_function(block) for block in ("RUNTIME_READINESS", "READY_STAMP", "RUNTIME_GATE"))
    previous, candidate = "a" * 40, "b" * 40
    values = {"candidate": candidate, "not-ready": candidate, "previous": previous, "bad-sha": "b" * 39}
    old_marker = tmp_path / "last-known-healthy-commit.txt"
    old_marker.write_text("c" * 40 + "\n")
    synced = tmp_path / "last-synced-commit.txt"
    verified = tmp_path / "last-runtime-verified-commit.txt"
    for path in (synced, verified):
        path.write_text(previous + "\n")
    cmd = ["bash", "-ec", definition + """
sleep() { :; }
curl() {
  case "${*: -1}" in
    */readyz) [ "$CORE_READY_FIXTURE" = 1 ] && printf 200 ;;
    */pair) [ "$WIZARD_FIXTURE" != offline ] && printf 200 ;;
    *:44710/internal/v1/runtime/source-commit)
      [ "$CORE_FIXTURE" != missing ] && printf '%s\\n200' "$CORE_FIXTURE" ;;
    *:8765/internal/v1/runtime/source-commit)
      if [ "$WIZARD_FIXTURE" = redirect ]; then printf '%s\\n302' "$CANDIDATE_FIXTURE"
      else [ "$WIZARD_FIXTURE" != missing ] && printf '%s\\n200' "$WIZARD_FIXTURE"; fi ;;
    *) return 2 ;;
  esac
}
verify_and_record_appliance_runtime "$1" "$2" "$3" "$4"
""", "test", str(tmp_path), candidate, previous, str(deferred)]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False, env={
        **os.environ, "EVA_USER": "root", "CANDIDATE_FIXTURE": candidate,
        "CORE_FIXTURE": values.get(core, core), "WIZARD_FIXTURE": values.get(wizard, wizard),
        "CORE_READY_FIXTURE": "0" if core == "not-ready" else "1",
    })
    assert (result.returncode == 0) == expect_sync, result.stderr
    assert synced.read_text() == (candidate if expect_sync else previous) + "\n"
    assert verified.read_text() == (candidate if expect_full else previous) + "\n"
    assert old_marker.read_text() == "c" * 40 + "\n"


@pytest.mark.parametrize(("fault", "expected", "ordered_services"), [
    ("none", 0, ["core", "wizard"]),
    ("core", 1, ["core", "core"]),
    ("core-restart", 1, ["core", "core"]),
    ("wizard", 1, ["core", "wizard", "core", "wizard"]),
    ("dirty", 2, ["core"]),
    ("concurrent-ref", 2, ["core"]),
    ("baseline", 2, []),
    ("baseline-sha", 2, []),
    ("other-files", 2, []),
    ("executable", 2, []),
    ("already-active", 0, []),
])
def test_native_asset_update_and_recovery_with_real_git_and_http(
    tmp_path: Path, fault: str, expected: int, ordered_services: list[str]
) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git(checkout, "init", "-b", "main")
    git(checkout, "config", "user.name", "Eva fixture")
    git(checkout, "config", "user.email", "fixture@example.invalid")
    asset = checkout / "src/eva/adapters/api/dashboard_static/index.html"
    asset.parent.mkdir(parents=True)
    asset.write_text("before\n")
    git(checkout, "add", ".")
    git(checkout, "commit", "-m", "baseline")
    baseline = git(checkout, "rev-parse", "HEAD")
    git(checkout, "switch", "-c", "candidate")
    asset.write_text("candidate\n")
    if fault == "executable":
        asset.chmod(0o755)
    if fault == "other-files":
        (checkout / "additional-dependency").write_text("new dependency\n")
    git(checkout, "add", ".")
    git(checkout, "commit", "-m", "candidate")
    candidate = git(checkout, "rev-parse", "HEAD")
    git(checkout, "switch", "main")

    # Stub only the service manager. Its restarts read the actual Git worktree
    # and expose the reported loaded commit through disposable HTTP servers.
    for service in ("core", "wizard"):
        (tmp_path / service).write_text(baseline)
    service_log = tmp_path / "restarts"
    service_log.touch()
    independent_state = tmp_path / "pairing-and-db-fixture"
    independent_state.write_bytes(b"untouched")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            service, path = self.path.lstrip("/").split("/", 1)
            if service not in ("core", "wizard"):
                self.send_error(404)
                return
            observed = (tmp_path / service).read_text()
            faulty = observed == candidate and (fault == service or (fault in ("dirty", "concurrent-ref") and service == "core"))
            status = 200
            if (path == "readyz" and (fault == "baseline" or faulty)) or (path == "pair" and faulty):
                status = 503
            self.send_response(status)
            self.end_headers()
            if path == "internal/v1/runtime/source-commit":
                self.wfile.write((candidate if fault == "baseline-sha" else observed).encode())

        def log_message(self, _format: str, *args: object) -> None:
            pass

    actual_curl = shutil.which("curl")
    assert actual_curl
    shell = (
        updater_function("RUNTIME_READINESS") + updater_function("NATIVE_ASSET_TRANSACTION") + r"""
eva_git() {
  local other
  if [ "$FIXTURE_FAULT" = concurrent-ref ] && [ "$1" = update-ref ]; then
    other="$(git -C "$EVA_REPO_DIR" commit-tree "$(git -C "$EVA_REPO_DIR" rev-parse HEAD^{tree})" \
      -p "$FIXTURE_CANDIDATE" -m operator-change)"
    git -C "$EVA_REPO_DIR" update-ref refs/heads/main "$other" "$FIXTURE_CANDIDATE"
  fi
  git -C "$EVA_REPO_DIR" "$@"
}
check_source() {
  test "$(eva_git symbolic-ref --short HEAD)" = main || exit 3
  test -z "$(eva_git status --porcelain --untracked-files=normal)" || exit 3
  BEFORE_SHA="$(eva_git rev-parse HEAD)"
}
sleep() { :; }
curl() {
  local args=("$@") url="${*: -1}" prefix
  case "$url" in
    *:44710/*) prefix=core ;;
    *:8765/*) prefix=wizard ;;
    *) return 2 ;;
  esac
  args[$(($# - 1))]="http://127.0.0.1:$FIXTURE_PORT/$prefix/${url#http://127.0.0.1:*/}"
  "$ACTUAL_CURL" "${args[@]}"
}
systemctl() {
  local service
  case "$2" in
    eva2-local-core.service) service=core ;;
    eva2-appliance-wizard.service) service=wizard ;;
    *) return 2 ;;
  esac
  eva_git rev-parse HEAD | tr -d '\n' > "$FIXTURE/$service"
  echo "$service" >> "$FIXTURE/restarts"
  if [ "$FIXTURE_FAULT" = core-restart ] && [ "$service" = core ] && [ "$(cat "$FIXTURE/core")" = "$FIXTURE_CANDIDATE" ]; then
    return 3
  fi
  if [ "$FIXTURE_FAULT" = dirty ]; then
    printf 'external local change\n' >> "$EVA_REPO_DIR/src/eva/adapters/api/dashboard_static/index.html"
  fi
}
apply_native_assets_transaction "$1" "$2"
"""
    )
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = subprocess.run(
                ["bash", "-ec", shell, "fixture", baseline, baseline if fault == "already-active" else candidate],
                env={**os.environ, "EVA_REPO_DIR": str(checkout), "FIXTURE": str(tmp_path),
                     "FIXTURE_FAULT": fault, "FIXTURE_CANDIDATE": candidate,
                     "FIXTURE_PORT": str(server.server_port), "ACTUAL_CURL": actual_curl},
                capture_output=True, text=True, timeout=20,
            )
        finally:
            server.shutdown()
            thread.join(timeout=3)
    assert result.returncode == expected, (fault, result.stdout, result.stderr)
    assert service_log.read_text().splitlines() == ordered_services
    assert independent_state.read_bytes() == b"untouched"
    if fault == "concurrent-ref":
        assert git(checkout, "log", "-1", "--format=%s") == "operator-change"
        assert git(checkout, "rev-parse", "HEAD^") == candidate
        assert git(checkout, "status", "--porcelain")
        return
    assert git(checkout, "rev-parse", "HEAD") == (candidate if fault in ("none", "dirty") else baseline)
    if fault == "dirty":
        assert "external local change" in asset.read_text() and git(checkout, "status", "--porcelain")
    else:
        observed = candidate if fault == "none" else baseline
        assert asset.read_text() == ("candidate\n" if fault == "none" else "before\n")
        assert (tmp_path / "core").read_text() == (tmp_path / "wizard").read_text() == observed
        assert git(checkout, "status", "--porcelain") == ""


def test_native_asset_option_cannot_combine_with_checks_or_wizard_deferral() -> None:
    for extras in (["--check-readiness-only"], ["--skip-wizard-restart"], ["/tmp/example"]):
        result = subprocess.run(
            ["bash", str(UPDATER), "--guarded-assets-only", *extras],
            capture_output=True, text=True, timeout=5,
        )
        assert result.returncode == 2 and "zonder andere opties" in result.stderr


def test_managed_update_keeps_version_bound_installation_running():
    import textwrap
    script = UPDATER.read_text()
    guard = script[script.index('    # A pinned installation'):script.index('    eva_git merge', script.index('    # A pinned installation'))]
    result = subprocess.run(["bash", "-c", """
        BEFORE_SHA=a AFTER_SHA=b
        systemctl() { echo EVA_CHARACTER_VOICE_OVERLAY=core; }
        update_abort() { exit 27; }
    """ + textwrap.dedent(guard)], check=False)
    assert result.returncode == 27


@pytest.mark.parametrize("old,expected", [("low", "high"), ("high", "high"), ("xhigh", "xhigh"), ("max", "max")])
def test_updater_keeps_astra_work_profile(old, expected):
    import textwrap
    script = UPDATER.read_text()
    source = script[script.index('        if mdl == "gpt-6.3-astra":'):script.index('        elif mdl == "gpt-6.2-astra":')]
    settings = {"EVA_CONVERSATION_REASONING_EFFORT": old}
    exec(textwrap.dedent(source), {"mdl": "gpt-6.3-astra", "kv": settings})
    assert settings == {"EVA_CONVERSATION_REASONING_EFFORT": expected,
                        "EVA_CONVERSATION_CONTACT_MODEL": "gpt-6.3-astra",
                        "EVA_CONVERSATION_CONTACT_REASONING_EFFORT": "low"}

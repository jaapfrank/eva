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
    helper.write_text("# EVA_SAFE_FAST_FORWARD_V1\n")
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
    with pytest.raises(ApplianceSourceUpdateError, match="nog geen veilige Git-voorcontrole"):
        update_checkout(repo, helper)
    assert git(repo, "rev-parse", "HEAD") == first


def test_readiness_requires_both_entrypoints(tmp_path: Path) -> None:
    curl = tmp_path / "curl"
    curl.write_text("""#!/bin/bash
case "${*: -1}" in
  */healthz) test "$CORE_FIXTURE" = 1 ;;
  */pair) test "$WIZARD_FIXTURE" = 1 ;;
  *) exit 2 ;;
esac
""")
    curl.chmod(0o755)
    for core, wizard, expected in [(0, 0, 1), (1, 0, 1), (0, 1, 1), (1, 1, 0)]:
        result = subprocess.run(
            ["bash", str(UPDATER), "--check-readiness-only"], capture_output=True, check=False,
            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
                 "CORE_FIXTURE": str(core), "WIZARD_FIXTURE": str(wizard)},
        )
        assert result.returncode == expected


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

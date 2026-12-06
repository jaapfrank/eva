"""Prove the shell entry point never deletes an existing WSL installation."""
import os
import shutil
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[3]
STAGER = ROOT / "deploy/appliance/stage-fresh-wsl-install.sh"


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), "-c", "user.name=Eva fixture",
         "-c", "user.email=fixture@example.invalid", *args],
        text=True,
    ).strip()


def archive(root, source_name="source with ' space"):
    source = root / source_name
    scripts = source / "deploy/appliance"
    scripts.mkdir(parents=True)
    (scripts / "firstboot-install-eva.sh").write_bytes(b"#!/bin/bash\r\n")
    (scripts / "update-eva.sh").write_bytes(b"#!/bin/bash\r\n")
    (source / "sentinel.txt").write_text(source_name)
    return source


def stage(source, target):
    return subprocess.run(["bash", str(STAGER), str(source), str(target)],
                          capture_output=True, timeout=15, check=False)


def test_git_stages_main_without_rewriting_source_or_copying_work_in_progress(tmp_path):
    source = archive(tmp_path)
    git(source, "init", "-q", "-b", "main")
    git(source, "add", ".")
    git(source, "commit", "-qm", "fresh fixture")
    main = git(source, "rev-parse", "HEAD")
    git(source, "checkout", "-qb", "local-edits")
    (source / "sentinel.txt").write_text("committed on local branch")
    git(source, "commit", "-qam", "local work")
    before = git(source, "rev-parse", "HEAD")
    (source / "sentinel.txt").write_text("uncommitted local work")
    (source / "private.env").write_text("fixture only")
    target = tmp_path / "install with spaces"
    result = stage(source, target)
    assert result.returncode == 0, result.stderr
    assert git(target, "rev-parse", "HEAD") == main
    assert git(target, "status", "--porcelain") == ""
    assert git(source, "rev-parse", "HEAD") == before
    assert (source / "sentinel.txt").read_text() == "uncommitted local work"
    assert (source / "private.env").is_file() and not (target / "private.env").exists()


def test_refuses_existing_or_symlink_target_and_cleans_failed_staging(tmp_path):
    source = archive(tmp_path)
    target = tmp_path / "existing"
    target.mkdir()
    original = target / ".uncommitted"
    original.write_text("owner work")
    redirect = tmp_path / "linked"
    redirect.symlink_to(target, target_is_directory=True)
    assert stage(source, target).returncode != 0
    assert stage(source, redirect).returncode != 0
    assert original.read_text() == "owner work"
    assert sorted(target.iterdir()) == [original]
    (source / "deploy/appliance/update-eva.sh").unlink()
    never_created = tmp_path / "missing"
    assert stage(source, never_created).returncode != 0
    assert not never_created.exists()
    assert not list(tmp_path.glob(".eva-fresh.*"))


def test_parallel_archive_attempts_commit_exactly_one_complete_install(tmp_path):
    sources = [archive(tmp_path, "one"), archive(tmp_path, "two")]
    target = tmp_path / "target"
    procs = [subprocess.Popen(["bash", str(STAGER), str(p), str(target)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE) for p in sources]
    for proc in procs:
        proc.communicate(timeout=15)
    assert sorted(p.returncode for p in procs) == [0, 1]
    winner = next(src.name for src, proc in zip(sources, procs) if proc.returncode == 0)
    assert (target / "sentinel.txt").read_text() == winner
    assert (target / "deploy/appliance/firstboot-install-eva.sh").read_bytes() == b"#!/bin/bash\n"
    assert (target / "deploy/appliance/update-eva.sh").read_bytes() == b"#!/bin/bash\n"
    assert not list(tmp_path.glob(".eva-fresh.*"))



def test_package_outage_does_not_publish_install_and_same_path_can_retry(tmp_path):
    source = archive(tmp_path)
    target = tmp_path / "install"
    commands = tmp_path / "bin"
    commands.mkdir()
    receipt = tmp_path / "apt-receipt"
    apt = commands / "apt-get"
    apt.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$@" > "$FIXTURE_APT_RECEIPT"\n'
        'exit "$FIXTURE_APT_RESULT"\n'
    )
    apt.chmod(0o755)
    env = {**os.environ, "PATH": f"{commands}:{os.environ['PATH']}",
           "FIXTURE_APT_RECEIPT": str(receipt), "FIXTURE_APT_RESULT": "100"}
    args = ["bash", str(STAGER), str(source), str(target), "--check-apt"]
    failed = subprocess.run(args, env=env, capture_output=True, timeout=15, check=False)
    assert failed.returncode == 1 and b"niet aangemaakt" in failed.stderr
    assert receipt.read_text().splitlines() == [
        "-o", "APT::Update::Error-Mode=any", "-o", "Acquire::Retries=1",
        "-o", "Acquire::http::Timeout=15", "-o", "Acquire::https::Timeout=15", "update",
    ]
    assert not target.exists() and not list(tmp_path.glob(".eva-fresh.*"))

    resumed = subprocess.run(args, env={**env, "FIXTURE_APT_RESULT": "0"},
                             capture_output=True, timeout=15, check=False)
    assert resumed.returncode == 0, resumed.stderr
    assert (target / "sentinel.txt").read_text() == source.name
    receipt.unlink()
    assert subprocess.run(args, env=env, capture_output=True, timeout=15, check=False).returncode == 1
    assert not receipt.exists()


def test_resume_runs_again_only_for_the_exact_interrupted_git_install(tmp_path):
    source = archive(tmp_path)
    (source / "deploy/appliance/firstboot-install-eva.sh").write_text(
        '#!/bin/sh\nprintf "firstboot\\n" >> "$FIXTURE_FIRSTBOOT_LOG"\n'
        'exit "$FIXTURE_FIRSTBOOT_RESULT"\n'
    )
    shutil.copyfile(STAGER, source / "deploy/appliance/stage-fresh-wsl-install.sh")
    git(source, "init", "-q", "-b", "main")
    git(source, "add", ".")
    git(source, "commit", "-qm", "resume fixture")
    expected = git(source, "rev-parse", "HEAD")
    commands = tmp_path / "bin"
    commands.mkdir()
    for name, script in {
        "apt-get": "#!/bin/sh\nexit 0\n",
        "systemctl": '#!/bin/sh\nprintf "%s\\n" "$FIXTURE_WIZARD_STATE"\n',
        "curl": '#!/bin/sh\nprintf "%s\\n" "$FIXTURE_SOURCE_SHA"\n',
    }.items():
        file = commands / name
        file.write_text(script)
        file.chmod(0o755)
    target = tmp_path / "install"
    marker = tmp_path / ".install-firstboot" / "pending"
    log = tmp_path / "firstboot.log"
    env = {
        **os.environ,
        "PATH": f"{commands}:{os.environ['PATH']}",
        "FIXTURE_FIRSTBOOT_LOG": str(log),
        "FIXTURE_SOURCE_SHA": expected,
        "FIXTURE_WIZARD_STATE": "inactive",
    }
    entry = ROOT / "deploy/appliance/run-wsl-firstboot.sh"

    def run(mode, *, boot_result="0", **options):
        return subprocess.run(
            ["bash", str(entry), str(source), str(target), mode],
            env={**env, "FIXTURE_FIRSTBOOT_RESULT": boot_result, **options},
            capture_output=True, timeout=15, check=False,
        )

    assert run("--fresh", boot_result="42").returncode == 42
    assert target.is_dir() and marker.is_file()
    assert marker.stat().st_mode & 0o777 == 0o600
    assert git(target, "rev-parse", "HEAD") == expected
    assert run("--fresh").returncode != 0
    assert run("--check-resume").returncode == 0
    assert run("--resume", FIXTURE_WIZARD_STATE="active").returncode != 0
    modified = target / "sentinel.txt"
    modified.write_text("owner edits")
    assert run("--resume").returncode != 0
    assert modified.read_text() == "owner edits"
    git(target, "checkout", "--", "sentinel.txt")
    modified.chmod(0o666)
    assert run("--resume").returncode != 0
    modified.chmod(0o644)
    backup = tmp_path / "old-tree"
    target.rename(backup)
    shutil.copytree(backup, target)
    assert run("--resume").returncode != 0
    target.rename(tmp_path / "unrelated-tree")
    backup.rename(target)
    assert log.read_text().splitlines() == ["firstboot"]

    completed = run("--resume")
    assert completed.returncode == 0, completed.stderr
    assert git(target, "rev-parse", "HEAD") == expected and not marker.exists()
    assert run("--resume").returncode != 0
    assert log.read_text().splitlines() == ["firstboot", "firstboot"]

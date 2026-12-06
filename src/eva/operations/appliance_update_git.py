"""Non-destructive source updates shared by the Wizard's Git paths."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

from eva.operations.appliance_release_evidence import ReleaseEvidenceError, require_green_release

SAFE_HELPER_MARK = b"EVA_SAFE_FAST_FORWARD_V3"


class ApplianceSourceUpdateError(RuntimeError):
    """The checkout or installed update helper failed a safety check."""


def update_checkout(repo: Path, helper: Path, *, require_managed: bool = False) -> tuple[str, str]:
    """Advance a clean main branch only. Never fall back after a helper fails."""
    if require_managed and (os.name == "nt" or not helper.is_file()):
        raise ApplianceSourceUpdateError(
            "De beheerde Eva-updater ontbreekt. Gebruik de installatie-updater; de Wizard wijzigt niets."
        )
    git_bin = shutil.which("git") or "git"

    def git(*args: str, timeout: float = 6.0) -> str:
        result = subprocess.run(
            [git_bin, "-c", f"safe.directory={repo}", "-c", "core.hooksPath=/dev/null",
             "-c", "core.fsmonitor=false", "-C", str(repo), *args],
            capture_output=True, text=True, check=False, timeout=timeout,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        if result.returncode:
            raise ApplianceSourceUpdateError(f"Git-voorcontrole mislukt ({args[0]}). Lokale code is niet geforceerd overschreven.")
        return result.stdout.strip()

    def clean_main() -> str:
        if Path(git("rev-parse", "--show-toplevel")).resolve() != repo.resolve():
            raise ApplianceSourceUpdateError("Kies de hoofdmap van Eva.")
        if git("symbolic-ref", "--quiet", "--short", "HEAD") != "main":
            raise ApplianceSourceUpdateError("Eva staat niet op de branch main; werkmap blijft behouden.")
        if git("status", "--porcelain", "--untracked-files=normal"):
            raise ApplianceSourceUpdateError("Lokale wijzigingen of nieuwe bestanden blijven behouden; gebruik een schone werkmap.")
        return git("rev-parse", "--verify", "HEAD")

    try:
        before = clean_main()
        git("fetch", "--no-tags", "--quiet", "origin", "refs/heads/main:refs/remotes/origin/main", timeout=15.0)
        candidate = git("rev-parse", "--verify", "refs/remotes/origin/main")
        try:
            git("merge-base", "--is-ancestor", before, candidate)
        except ApplianceSourceUpdateError as error:
            raise ApplianceSourceUpdateError("De lokale en externe geschiedenis wijken af; lokale commits blijven behouden.") from error
        try:
            require_green_release(candidate)
        except ReleaseEvidenceError as error:
            raise ApplianceSourceUpdateError(str(error)) from error
        if clean_main() != before:
            raise ApplianceSourceUpdateError("De lokale versie veranderde tijdens de voorcontrole.")
        if os.name != "nt" and helper.is_file():
            if SAFE_HELPER_MARK not in helper.read_bytes():
                raise ApplianceSourceUpdateError(
                    "De geïnstalleerde updater heeft nog geen controle op geteste GitHub-versies; werk de updater eerst bij."
                )
            result = subprocess.run(
                ["sudo", "-n", str(helper), "--skip-wizard-restart"],
                capture_output=True, text=True, check=False, timeout=120.0,
            )
            if result.returncode:
                raise ApplianceSourceUpdateError("De geïnstalleerde updater meldde een fout; geen alternatieve update uitgevoerd.")
        elif require_managed:
            raise ApplianceSourceUpdateError("De beheerde Eva-updater is niet meer beschikbaar.")
        else:
            git("merge", "--ff-only", "--no-overwrite-ignore", "--quiet", candidate, timeout=15.0)
        after = git("rev-parse", "--verify", "HEAD")
        if after != candidate:
            raise ApplianceSourceUpdateError("De werkmap staat niet op de gecontroleerde updateversie.")
        return git("rev-parse", "--short", before), git("rev-parse", "--short", after)
    except (OSError, subprocess.SubprocessError) as error:
        raise ApplianceSourceUpdateError("De Git-voorcontrole of updater kon niet worden afgerond.") from error

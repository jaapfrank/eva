"""Stage the verified Git candidate's Python packages outside the live venv."""

import ctypes
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def exchange(current: Path, candidate: Path) -> None:
    # Linux renameat2(RENAME_EXCHANGE) leaves both directories intact on failure.
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    if rename(-100, os.fsencode(current), -100, os.fsencode(candidate), 2):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def stage(current: Path, repo: Path, revision: str) -> Path | None:
    if not (current / "pyvenv.cfg").is_file() or current.is_symlink():
        raise RuntimeError("Geen zelfstandige virtuele Eva-omgeving.")
    with tempfile.TemporaryDirectory(prefix="eva-lock-") as scratch:
        deploy = Path(scratch) / "deploy"
        helper = deploy / "appliance/install-runtime-dependencies.sh"
        helper.parent.mkdir(parents=True)
        for file in (
            helper, deploy / "requirements-4d.lock", deploy / "requirements-appliance-arm64.lock",
            deploy / "requirements-optional-models.lock", deploy / "requirements-appliance.lock",
        ):
            file.write_bytes(subprocess.check_output([
                "git", "-c", f"safe.directory={repo}", "-C", str(repo), "show",
                f"{revision}:{file.relative_to(scratch)}",
            ]))
        probe = subprocess.run(["bash", helper, current / "bin/python", "--probe"])
        if probe.returncode == 0:
            return None
        if probe.returncode != 10:
            raise RuntimeError("Controle van de Python-pakketten is mislukt.")
        candidate = Path(tempfile.mkdtemp(prefix=".eva-stage-", dir=current.parent))
        try:
            shutil.copytree(current, candidate, dirs_exist_ok=True, symlinks=True)
            # uv emits relocatable launchers for new console scripts in this copy.
            config = candidate / "pyvenv.cfg"
            if config.is_symlink() or (candidate / "bin").is_symlink():
                raise RuntimeError("Ongeschikte gekoppelde Python-omgeving.")
            lines = [line for line in config.read_text().splitlines() if not line.startswith("relocatable")]
            config.write_text("\n".join([*lines, "relocatable = true", ""]))
            subprocess.run(["bash", helper, candidate / "bin/python"], check=True, stdout=sys.stderr)
            # pip and older uv can still emit absolute interpreter paths.
            for script in (candidate / "bin").iterdir():
                if script.is_symlink() or not script.is_file():
                    continue
                with script.open("rb") as stream:
                    header = stream.read(1024)
                if header.startswith(b"#!") and os.fsencode(candidate) in header:
                    script.write_bytes(script.read_bytes().replace(os.fsencode(candidate), os.fsencode(current)))
            exchange(current, candidate)
        except BaseException:
            shutil.rmtree(candidate)
            raise
        return candidate


def main() -> None:
    mode, location, *args = sys.argv[1:]
    current = Path(location)
    if mode == "prepare":
        print(stage(current, Path(args[0]), args[1]) or "")
        return
    backup = Path(args[0])
    if (mode not in {"rollback", "finish"} or backup.parent != current.parent
            or not backup.name.startswith(".eva-stage-") or backup.is_symlink()
            or not (backup / "pyvenv.cfg").is_file()):
        raise RuntimeError("Ongeldige tijdelijke Eva-omgeving.")
    if mode == "rollback":
        exchange(current, backup)
    shutil.rmtree(backup)


if __name__ == "__main__":
    main()

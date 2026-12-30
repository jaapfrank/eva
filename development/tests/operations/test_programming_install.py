"""Check the exact stdlib-only service files without installing a unit or using Docker."""

from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(not shutil.which("bash") or not Path("/usr/bin/python3").exists(), reason="Linux installer")
def test_installation_imports_its_own_workspace_and_receipt_modules(tmp_path):
    deploy = Path(__file__).resolve().parents[3] / "deploy/programming-workspace"
    install = (deploy / "install.sh").read_text()
    files = install[install.index("install -d -m 0755"):install.index("install -d -m 0750")]
    subprocess.run(["bash", "-ec", 'code="$1"\n' + files, "install", str(tmp_path)], cwd=deploy, check=True)
    subprocess.run(
        ["/usr/bin/python3", "-ESsB", "-c",
         "from pathlib import Path; import eva.operations.programming_service, eva.private_files; "
         "assert Path(eva.private_files.__file__).resolve().is_relative_to(Path.cwd())"],
        cwd=tmp_path, check=True,
    )

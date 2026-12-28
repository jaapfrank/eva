"""Use the matching Rust extensions in disposable GitHub test environments."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig


def prepare_native_tests() -> None:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    root = Path(__file__).resolve().parents[2]
    target = Path(os.environ["RUNNER_TEMP"]) / "eva-modules"
    # The main job already built both modules. Independent browser and
    # integration jobs have a separate runner and no build step.
    for crate in ("dialogue", "text"):
        module = f"eva_{crate}_rs.so"
        library = target / module
        if not library.is_file():
            subprocess.run(
                ["cargo", "build", "--locked", "--manifest-path",
                 str(root / "native" / f"eva-{crate}-rs" / "Cargo.toml")],
                env={**os.environ, "PYO3_PYTHON": sys.executable, "CARGO_TARGET_DIR": str(target)},
                check=True,
            )
            shutil.copyfile(target / "debug" / ("lib" + module), library)
    sys.path.insert(0, str(target))
    # Some subprocess tests deliberately replace PYTHONPATH. Keep this
    # registration confined to the job's disposable virtual environment.
    if sys.prefix != sys.base_prefix:
        registration = Path(sysconfig.get_path("platlib")) / "eva-test-runtime.pth"
        registration.write_text(str(target) + "\n", encoding="utf-8")

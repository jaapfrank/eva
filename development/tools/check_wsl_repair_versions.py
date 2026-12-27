"""Read-only comparison of both repair evaluators and their matching replay code."""
import argparse
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2] / "src/eva/operations"


def differences(core: Path, host: Path, *, source: Path = SOURCE) -> list[str]:
    """Pass the active operations directories, including any installed overlay."""
    errors = []
    for role, folder, replay in (
        ("core", core, "runtime_repair_application.py"),
        ("host", host, "wsl_repair_image.py"),
    ):
        for name in ("runtime_repair_evaluation.py", replay):
            try:
                wanted = (source / name).read_bytes()
                if not wanted or (folder / name).read_bytes() != wanted:
                    errors.append(f"{role} {name} differs")
            except OSError:
                errors.append(f"{role} {name} unavailable")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core-operations", type=Path, required=True)
    parser.add_argument("--host-operations", type=Path, required=True)
    args = parser.parse_args()
    errors = differences(args.core_operations, args.host_operations)
    for problem in errors:
        print(problem)
    if not errors:
        print("Both repair evaluators and replay modules match the source.")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())

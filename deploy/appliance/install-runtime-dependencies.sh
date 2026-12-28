#!/usr/bin/env bash
# Install the same audited package set during first boot and subsequent updates.
set -euo pipefail
python_bin="${1:?Geef het Python-pad van de virtuele Eva-omgeving op}"
deploy="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
locks=("$deploy/requirements-4d.lock" "$deploy/requirements-optional-models.lock" "$deploy/requirements-appliance.lock")

case "$(uname -m)" in
  x86_64) ;;
  aarch64|arm64) locks=("$deploy/requirements-appliance-arm64.lock") ;;
  *) echo "Onbekende architectuur voor de Eva-appliance." >&2; exit 1 ;;
esac

# Avoid touching an up-to-date installation, including on an offline host.
# A managed wheel overlay must be replaced along with its signed receipt.
check_versions() {
  "$python_bin" -I - "${locks[@]}" <<'PY'
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import re
import sys

if sys.prefix == sys.base_prefix or sys.version_info[:2] != (3, 12):
    sys.exit("De appliance vereist een eigen Python 3.12-omgeving.")
expected = {}
for path in sys.argv[1:]:
    for row in Path(path).read_text(encoding="utf-8").splitlines():
        if not row or row.startswith("#"):
            continue
        match = re.fullmatch(r"([a-z0-9-]+)==([a-z0-9.]+) --hash=sha256:[0-9a-f]{64}", row)
        if not match or match[1] in expected:
            sys.exit(f"Ongeldige of dubbele pakketregel in {path}.")
        expected[match[1]] = match[2]
for name, pin in expected.items():
    try:
        if version(name) == pin:
            continue
    except PackageNotFoundError:
        pass
    sys.exit(10)
PY
}

if check_versions; then exit 0; else status=$?; fi
if [ "$status" -ne 10 ]; then exit "$status"; fi
if [ -e /opt/eva/effective-dependency.json ]; then
  echo "Werk de beheerde Python-pakketten samen met hun installatiebewijs bij." >&2
  exit 1
fi

if [ "${2:-}" = --probe ]; then exit 10; fi
if command -v uv >/dev/null 2>&1; then
  install_cmd=(uv pip install --python "$python_bin")
  check_cmd=(uv pip check --python "$python_bin")
else
  install_cmd=("$python_bin" -I -m pip install)
  check_cmd=("$python_bin" -I -m pip check)
fi
# Vosk requires srt, which only ships a source archive. Install its pinned
# build backend first so the build never resolves an unpinned setuptools.
if [ "${#locks[@]}" -eq 1 ]; then
  grep -v '^srt==' "${locks[0]}" | "${install_cmd[@]}" --only-binary=:all: --require-hashes -r -
  "${install_cmd[@]}" --no-build-isolation --require-hashes -r "${locks[0]}"
else
  core=(--require-hashes -r "${locks[0]}" -r "${locks[1]}")
  "${install_cmd[@]}" --only-binary=:all: "${core[@]}"
  "${install_cmd[@]}" --no-build-isolation "${core[@]}" -r "${locks[2]}"
fi
"${check_cmd[@]}"
check_versions

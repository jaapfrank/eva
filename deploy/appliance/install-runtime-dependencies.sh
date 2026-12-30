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

# Probes are read-only. An up-to-date installation never needs the network.
mode="${2:-}"
# A managed wheel overlay must be replaced along with its signed receipt.
check_versions() {
  "$python_bin" -I -B - "$mode" "${locks[@]}" <<'PY'
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import re
import sys

if sys.prefix == sys.base_prefix or sys.version_info[:2] != (3, 12):
    sys.exit("De appliance vereist een eigen Python 3.12-omgeving.")
expected = {}
for path in sys.argv[2:]:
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

# These two lazy SDK modules can require tens of MiB just to compile on
# first use. Prime only missing bytecode in the installed or staged venv.
# Do not import provider code or write through links or into managed overlays.
if sys.argv[1] == "--probe" or Path("/opt/eva/effective-dependency.json").exists():
    sys.exit(0)

import base64
import hashlib
from importlib.metadata import distribution
from importlib.util import cache_from_source
import py_compile
import sysconfig

site = Path(sysconfig.get_path("purelib"))
for package, relative in (
    ("genai-prices", "genai_prices/data.py"),
    ("openai", "openai/resources/responses/responses.py"),
):
    if package not in expected or not site.is_relative_to(Path(sys.prefix).resolve()):
        continue
    source = site / relative
    cache = Path(cache_from_source(str(source)))
    try:
        if (cache.exists() or cache.is_symlink() or cache.parent.resolve() != cache.parent
                or not source.is_file() or source.resolve() != source):
            continue
        entry = next((f for f in distribution(package).files or () if str(f) == relative), None)
        if not entry or not entry.hash or entry.hash.mode != "sha256" or entry.locate() != source:
            continue
        digest = hashlib.sha256(source.read_bytes()).digest()
        if base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == entry.hash.value:
            py_compile.compile(str(source), doraise=True)
    except (OSError, RuntimeError, py_compile.PyCompileError):
        continue  # Optional cache only. Leave the normal lazy import in charge.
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

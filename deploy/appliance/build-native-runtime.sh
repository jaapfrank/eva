#!/bin/bash
# Build the two matching Linux artifacts without installing or restarting a service.
set -euo pipefail
umask 077
here=$(cd "$(dirname "$0")/../.." && pwd)
cd "$here"
: "${PYO3_PYTHON:?Set to the absolute path of the appliance Python interpreter}"
test -x "$PYO3_PYTHON"
test "$(uname -s)" = Linux
dest=${1:?Supply an unused output directory}
mkdir -m 700 "$dest"
dest=$(realpath "$dest")
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$dest/build}"
for package in eva-dialogue-rs eva-worker-rs; do
    cargo build --locked --release --manifest-path "native/$package/Cargo.toml"
done
install -m 755 "$CARGO_TARGET_DIR/release/eva-worker-rs" "$dest/eva-worker-rs"
install -m 644 "$CARGO_TARGET_DIR/release/libeva_dialogue_rs.so" "$dest/eva_dialogue_rs.so"
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$dest:$here/src" "$PYO3_PYTHON" -c '
from eva.bootstrap.dialogue_runtime import backend
from pathlib import Path
import sys
assert Path(backend.__file__).samefile(Path(sys.argv[1]) / "eva_dialogue_rs.so")
assert backend.INTERFACE_VERSION == 2
' "$dest"
sha256sum native/eva-{dialogue,worker}-rs/{Cargo.toml,Cargo.lock,src/*.rs} \
    src/eva/bootstrap/{delegated_work_service,dialogue_runtime,dialogue_compat,runtime}.py > "$dest/sources.sha256"
(cd "$dest" && sha256sum eva-worker-rs eva_dialogue_rs.so > artifacts.sha256)

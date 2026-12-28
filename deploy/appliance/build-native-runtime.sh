#!/bin/bash
# Build the matching Linux artifacts without installing or restarting a service.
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
# Only reuse builds for the identical native source tree. Cargo's mtime
# checks alone cannot distinguish multiple worktrees of the same version.
source_key=$(sha256sum native/eva-{dialogue,text,worker}-rs/{Cargo.toml,Cargo.lock,src/*.rs} \
    native/eva-dialogue-rs/src/{cycle,preparation}/*.rs | sha256sum | cut -d' ' -f1)
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$dest/build}/$source_key"
for package in eva-dialogue-rs eva-text-rs eva-worker-rs; do
    cargo build --locked --release --manifest-path "native/$package/Cargo.toml"
done
install -m 755 "$CARGO_TARGET_DIR/release/eva-worker-rs" "$dest/eva-worker-rs"
install -m 644 "$CARGO_TARGET_DIR/release/libeva_dialogue_rs.so" "$dest/eva_dialogue_rs.so"
install -m 644 "$CARGO_TARGET_DIR/release/libeva_text_rs.so" "$dest/eva_text_rs.so"
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$dest:$here/src" "$PYO3_PYTHON" -c '
from eva.bootstrap.dialogue_runtime import backend
from pathlib import Path
import sys
import eva_text_rs
assert Path(eva_text_rs.__file__).samefile(Path(sys.argv[1]) / "eva_text_rs.so")
assert eva_text_rs.INTERFACE_VERSION == 1
assert backend.CHANNEL_VERSION == backend.MODEL_CYCLE_VERSION == backend.PREPARATION_VERSION == 1
assert backend.prepare_conversation and backend.conversation_generate and eva_text_rs.decode_contract
assert eva_text_rs.encode_validated and eva_text_rs.model_fits and eva_text_rs.permitted_scalars
assert eva_text_rs.ProviderStream and eva_text_rs.rank_tools
assert hasattr(eva_text_rs.Vocabulary, "bound_recall")
assert Path(backend.__file__).samefile(Path(sys.argv[1]) / "eva_dialogue_rs.so")
assert backend.INTERFACE_VERSION == 2
assert backend.RECEIPT_INDEX_VERSION == 1 and backend.ReceiptIndex and backend.literal_view
' "$dest"
sha256sum native/eva-{dialogue,text,worker}-rs/{Cargo.toml,Cargo.lock,src/*.rs} \
    native/eva-dialogue-rs/src/{cycle,preparation}/*.rs \
    src/eva/contracts/{base,canonical_json}.py \
    src/eva/application/{conversation,conversation_cycle,conversation_cycle_compat,conversation_preparation,conversation_preparation_compat,conversation_guidance}.py \
    src/eva/adapters/{local_tokenizer,model/pydantic_conversation,model/receipt_context,model/openai_codex_provider,model/tool_relevance,projection/hindsight}.py \
    src/eva/bootstrap/{delegated_work_service,dialogue_channels,dialogue_runtime,dialogue_compat,runtime}.py > "$dest/sources.sha256"
(cd "$dest" && sha256sum eva-worker-rs eva_dialogue_rs.so eva_text_rs.so > artifacts.sha256)

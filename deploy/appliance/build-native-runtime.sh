#!/bin/bash
# Build the matching Linux artifacts without installing or restarting a service.
set -euo pipefail
umask 077
export LC_ALL=C
unset PYTHONOPTIMIZE PYTHONHOME
here=$(cd "$(dirname "$0")/../.." && pwd)
cd "$here"
: "${PYO3_PYTHON:?Set to the absolute path of the appliance Python interpreter}"
test -x "$PYO3_PYTHON"
test "$(uname -s)" = Linux
verify() {
PYTHONPATH="$here/src:$1" "$PYO3_PYTHON" -BsP -c '
from eva.bootstrap.dialogue_runtime import backend
from pathlib import Path
import sys
import eva_text_rs
assert Path(eva_text_rs.__file__).samefile(Path(sys.argv[1]) / "eva_text_rs.so")
assert eva_text_rs.INTERFACE_VERSION == 1
assert eva_text_rs.BIOMETRICS_VERSION == eva_text_rs.SPEECH_PCM_VERSION == 1
assert eva_text_rs.pcm_peak(bytes([0,128])) == 32768
assert backend.WORK_VERSION == 1
assert eva_text_rs.WYOMING_VERSION == 1 and eva_text_rs.WyomingDecoder().feed(b"{\"type\":\"describe\"}\n")[1] == 1
assert eva_text_rs.pcm_normalize(bytes([129]),8000,1,1) == bytes([0,1])*2
assert backend.POLICY_VERSION == backend.SCHEDULING_VERSION == 1
assert backend.CHANNEL_VERSION == backend.MODEL_CYCLE_VERSION == backend.PREPARATION_VERSION == 1
assert backend.DIRECT_CYCLE_VERSION == 1
assert backend.HEARTBEAT_CONDITION_VERSION == 1
assert backend.ROOM_SIGNAL_VERSION == 1 and backend.room_ingest and backend.room_decay
assert backend.MICROPHONE_VERSION == 1 and backend.sample_decision and backend.publication and backend.speaker_fresh
assert eva_text_rs.SpeechChunks and eva_text_rs.spoken_text
assert eva_text_rs.RENDER_PARTS_VERSION == 1
assert eva_text_rs.render_parts("a b", 2, 25) == ["a ", "b"] and eva_text_rs.literal_parts("abc") == ["abc"]
assert backend.prepare_conversation and backend.run_model_cycle and backend.spoken_numbers("2+2") == "Dat is 4." and eva_text_rs.decode_contract
assert eva_text_rs.encode_validated and eva_text_rs.model_fits and eva_text_rs.permitted_scalars
assert eva_text_rs.ProviderStream and eva_text_rs.SELECTION_VERSION == 3 and eva_text_rs.direct_tools
assert hasattr(eva_text_rs.Vocabulary, "bound_recall")
assert Path(backend.__file__).samefile(Path(sys.argv[1]) / "eva_dialogue_rs.so")
assert backend.INTERFACE_VERSION == 2
for extension in (backend, eva_text_rs):
    if len(extension.__all__) != len(set(extension.__all__)):
        raise RuntimeError(f"duplicate native exports in {extension.__name__}")
assert backend.RECEIPT_INDEX_VERSION == 1 and backend.ReceiptIndex and backend.literal_view
from eva.application import task_runtime
task_runtime.require_runtime()
assert backend.CONTEXT_PLAN_VERSION == backend.TASK_RUNTIME_VERSION == 1
assert task_runtime.engine() is backend
assert backend.RECEIPT_RENDER_VERSION == 1
assert backend.RECEIPT_INPUT_VERSION == 1 and backend.receipt_pairs and backend.receipt_phase_input
assert backend.WORKING_CONTEXT_VERSION == 1 and callable(backend.retain_working_reads)
assert backend.RECORDER_VERSION == 1 and callable(backend.recorder_matches)
assert eva_text_rs.presence_lookup and eva_text_rs.presence_store and eva_text_rs.presence_forget
from eva.operations import realtime_voice_codec
assert eva_text_rs.MEMORY_SELECTION_VERSION == 1
assert callable(eva_text_rs.memory_reflection_candidates)
assert eva_text_rs.VOICE_VERSION == 1 and realtime_voice_codec._native is eva_text_rs
assert all(callable(getattr(eva_text_rs, name)) for name in ("voice_request", "voice_created", "voice_completion"))
assert backend.INITIATIVE_VERSION == 1 and callable(backend.initiative_once)
assert callable(backend.state_key) and callable(backend.idle_capacity)
assert backend.SENSORY_AGE_VERSION == 1 and callable(backend.stale_batch)
assert backend.RECALL_SIZE_VERSION == 1 and callable(eva_text_rs.validated_size)
assert eva_text_rs.MEMORY_RECOVERY_VERSION == 1 and all(callable(getattr(eva_text_rs, name)) for name in (
    "memory_recover", "memory_read_late", "memory_accept_completed", "memory_settle_erasure",
))
assert eva_text_rs.MEMORY_BACKGROUND_VERSION == 1
assert all(callable(getattr(eva_text_rs, "memory_" + task)) for task in (
    "run", "services", "dream", "immediate", "reflect",
))
' "$1"
test "$("$2" --version)" = "eva-worker-rs dispatch/2"
}

# Only reuse builds for the identical native source tree. Cargo's mtime
# checks alone cannot distinguish multiple worktrees of the same version.
shopt -s globstar nullglob
native_sources=(
    native/eva-native-rs/src/{inventory,schedule,wyoming,voiceprint,speaker,enroll,neural,speech_pcm}.rs
    native/eva-{dialogue,text,worker}-rs/{Cargo.toml,Cargo.lock,src/**/*.rs,src/**/*.json}
)
shopt -u globstar nullglob
source_key=$(sha256sum "${native_sources[@]}" | sha256sum | cut -d' ' -f1)
case "${1:?Geef een uitvoermap of controleoptie op}" in
  --key) echo "$source_key"; exit ;;
  --verify) verify "$2" "$3"; exit ;;
esac
dest=$1
mkdir -m 700 "$dest"
dest=$(realpath "$dest")
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$dest/build}/$source_key"
for package in eva-dialogue-rs eva-text-rs eva-worker-rs; do
    cargo build --locked --release --manifest-path "native/$package/Cargo.toml"
done
install -m 755 "$CARGO_TARGET_DIR/release/eva-worker-rs" "$dest/eva-worker-rs"
install -m 644 "$CARGO_TARGET_DIR/release/libeva_dialogue_rs.so" "$dest/eva_dialogue_rs.so"
install -m 644 "$CARGO_TARGET_DIR/release/libeva_text_rs.so" "$dest/eva_text_rs.so"
verify "$dest" "$dest/eva-worker-rs"
sha256sum "${native_sources[@]}" \
    src/eva/application/{task_runtime,personal_interests,cron_schedule,free_will,eva_heartbeat,holostage,memory_background}.py \
    src/eva/adapters/postgres/{memory_outbox,sensory_events,conversation_actions,scheduled_catchup,scheduled_work,scheduled_work_watch,delegated_work_actions}.py \
    src/eva/voice_service/{media,codex_media,display_reader,pcm,realtime_tts,codex_speaker_audio}.py \
    src/eva/adapters/api/{app,dashboard_holostage}.py src/eva/adapters/connectors/home_assistant.py src/eva/operations/{appliance_realtime_voice,realtime_voice_codec}.py \
    src/eva/contracts/{base,canonical_json}.py \
    src/eva/application/{conversation,conversation_preparation,conversation_guidance}.py \
    src/eva/adapters/{local_tokenizer,model/pydantic_conversation,model/programming_history,model/codex_projection,model/tool_namespaces,model/openai_codex_provider,projection/hindsight}.py \
    src/eva/bootstrap/{runtime_settings,idle_capacity,delegated_work_service,dialogue_runtime,runtime}.py > "$dest/sources.sha256"
(cd "$dest" && sha256sum eva-worker-rs eva_dialogue_rs.so eva_text_rs.so > artifacts.sha256)

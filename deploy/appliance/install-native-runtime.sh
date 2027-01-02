#!/usr/bin/env bash
# Runs as the appliance user in a new or staged venv, before the service switch.
set -euo pipefail
umask 077
export PYO3_PYTHON="${1:?Geef de interpreter van de Eva-omgeving op}"
export PATH="$HOME/.cargo/bin:$PATH"
dir="$(cd "$(dirname "$0")" && pwd)"
builder="$dir/build-native-runtime.sh"
platlib() {
  "$1" -I -c '
import sys, sysconfig
if sys.prefix == sys.base_prefix or sys.version_info[:2] != (3, 12):
    sys.exit("De appliance vereist een eigen Python 3.12-omgeving.")
print(sysconfig.get_path("platlib"))'
}
site=$(platlib "$PYO3_PYTHON")
bin="$(dirname "$PYO3_PYTHON")"
key="$(bash "$builder" --key)"
worker="$bin/eva-worker-rs"
receipt="$site/eva-runtime.sha256"
modules=(eva_dialogue_rs.so eva_text_rs.so)
manifest() {
  echo "# $key"
  (cd "$site" && sha256sum "${modules[@]}")
  (cd "$bin" && sha256sum eva-worker-rs)
}
# The isolated reader has no core dependencies. Validate the main installation
# first, then test the exact library with the reader interpreter before switching.
if [[ "${2:-}" == --reader ]]; then
  reader="${3:?Geef de interpreter van de schermlezer op}"
  target=$(platlib "$reader")
  [[ ! "$site" -ef "$target" ]] || exit 2
  bash "$0" "$PYO3_PYTHON" --probe
  tmp=$(mktemp -d "$target/.eva-reader-XXXXXXXX")
  trap 'rm -rf -- "$tmp"' EXIT
  # Keep a single PCM binary. The updater exchanges the entire main venv
  # at this stable path, so new reader processes also follow a rollback.
  ln -s -- "$site/eva_text_rs.so" "$tmp/eva_text_rs.so"
  "$reader" -IB -c '
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
import eva_text_rs as pcm
assert Path(pcm.__file__).samefile(Path(sys.argv[1]) / "eva_text_rs.so")
assert pcm.SPEECH_PCM_VERSION == 1 and pcm.pcm_peak(bytes([0,128])) == 32768
assert all(callable(getattr(pcm, name)) for name in ("clean_text_for_tts", "PcmPacketizer", "DisplaySpeechWindow"))
' "$tmp"
  mv -T "$tmp/eva_text_rs.so" "$target/eva_text_rs.so"
  exit 0
fi
# Check exactly these files. Never execute commands or follow paths from a receipt.
if [[ -f "$receipt" && -x "$worker" ]] && manifest 2>/dev/null | cmp -s - "$receipt"; then
  bash "$builder" --verify "$site" "$worker"
  exit 0
fi
if [[ "${2:-}" == --probe ]]; then exit 10; fi

tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT
dist="$tmp/dist"
pins="$dir/runtime-linux-x86_64.sha256"
prebuilt() {
  [[ "$(uname -m)" == x86_64 && "$(head -1 "$pins")" == "# $key" ]] || return 1
  local base="https://github.com/jaapfrank/eva/releases/download/rust-runtime-${key:0:16}" name
  mkdir "$dist" || return 1
  for name in eva-worker-rs "${modules[@]}"; do
    curl -fsSL --proto '=https' --max-time 90 --retry 1 "$base/$name" -o "$dist/$name" || return 1
  done
  (cd "$dist" && sha256sum eva-worker-rs "${modules[@]}") | cmp -s - <(tail -n +2 "$pins") || return 1
  chmod 755 "$dist/eva-worker-rs" || return 1
  bash "$builder" --verify "$dist" "$dist/eva-worker-rs"
}
if ! prebuilt; then
  echo "Eva bouwt de drie Rust-onderdelen uit de vergrendelde bronnen." >&2
  if ! cargo --version >/dev/null 2>&1 && command -v rustup >/dev/null; then
    rustup toolchain install stable --profile minimal
    export RUSTUP_TOOLCHAIN=stable
  fi
  dist="$tmp/local"
  bash "$builder" "$dist"
fi
install -m 755 "$dist/eva-worker-rs" "$worker"
install -m 644 "$dist"/{eva_dialogue_rs.so,eva_text_rs.so} "$site/"
bash "$builder" --verify "$site" "$worker"
manifest > "$receipt"

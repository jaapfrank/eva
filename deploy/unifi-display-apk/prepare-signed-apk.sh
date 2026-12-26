#!/usr/bin/env bash
# Signs an already built Eva APK locally. Never modifies the key, original APK or a device.
set -euo pipefail

usage() {
    echo 'Usage: bash prepare-signed-apk.sh input.apk output.apk existing-keystore alias (--upgrade-from installed.apk | --fresh-install)' >&2
    exit 2
}
(( $# == 5 || $# == 6 )) || usage
input=$1 output=$2 keystore=$3 alias=$4 mode=$5
[[ -n "$alias" ]] || usage
[[ -f "$input" ]] || { echo 'Input APK not found.' >&2; exit 2; }
[[ -f "$keystore" ]] || { echo 'Signing keystore not found.' >&2; exit 2; }
[[ ! -e "$output" && ! -L "$output" ]] || { echo 'Output already exists; refusing to replace it.' >&2; exit 2; }
case "$mode" in
    --upgrade-from) [[ $# == 6 && -f "$6" ]] || usage; old=$6 ;;
    --fresh-install) [[ $# == 5 ]] || usage ;;
    *) usage ;;
esac

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sdk="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
tools="${EVA_ANDROID_BUILD_TOOLS:-$sdk/build-tools/34.0.0}"
[[ -x "$tools/aapt2" && -x "$tools/apksigner" && -x "$tools/zipalign" ]] || {
    echo 'Android build-tools 34.0.0 (aapt2, apksigner and zipalign) are required.' >&2
    exit 2
}
export EVA_ANDROID_BUILD_TOOLS="$tools"
meta=$("$tools/aapt2" dump badging "$input" | sed -n '1p')
[[ "$meta" == "package: name='nl.jaapfrank.eva.display' versionCode="* ||
   "$meta" == "package: name='nl.jaapfrank.eva.display.voice' versionCode="* ]] || {
    echo 'Input is not the Eva UniFi APK.' >&2
    exit 1
}
dest="$(dirname "$output")"
[[ -d "$dest" ]] || usage
scratch="$(mktemp -d "$dest/.eva-signing.XXXXXXXX")"
trap 'rm -f -- "$scratch/signed.apk" "$scratch/signed.apk.idsig"; rmdir -- "$scratch"' EXIT
args=(--ks "$keystore" --ks-key-alias "$alias" --v4-signing-enabled false)
# Interactive by default. CI may supply passwords by environment reference,
# never as command-line literals, in tracked files, or in process tracing.
if [[ -n "${EVA_UNIFI_STORE_PASSWORD:-}" ]]; then args+=(--ks-pass env:EVA_UNIFI_STORE_PASSWORD); fi
if [[ -n "${EVA_UNIFI_KEY_PASSWORD:-}" ]]; then args+=(--key-pass env:EVA_UNIFI_KEY_PASSWORD); fi
"$tools/zipalign" -c 4 "$input" >/dev/null
"$tools/apksigner" sign "${args[@]}" --out "$scratch/signed.apk" "$input"
"$tools/apksigner" verify --min-sdk-version 28 --max-sdk-version 28 "$scratch/signed.apk"
if [[ "$mode" == --upgrade-from ]]; then
    bash "$here/verify-apk-upgrade.sh" "$old" "$scratch/signed.apk"
else
    echo 'Fresh-install build only; no compatibility with an existing Eva installation has been verified.'
fi
# Publish only after checks succeed; never replace any existing file.
ln -T -- "$scratch/signed.apk" "$output"
echo 'Verified signed APK written. No device was changed.'

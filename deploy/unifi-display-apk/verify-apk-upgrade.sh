#!/usr/bin/env bash
# Read-only gate: does not connect to, uninstall, or update any device.
set -euo pipefail

if [[ $# != 2 || ! -f "$1" || ! -f "$2" ]]; then
    echo "Usage: bash verify-apk-upgrade.sh previous.apk candidate.apk" >&2
    exit 2
fi
sdk="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
tools="${EVA_ANDROID_BUILD_TOOLS:-$sdk/build-tools/34.0.0}"
package=nl.jaapfrank.eva.display
[[ -x "$tools/aapt2" && -x "$tools/apksigner" ]] || {
    echo "Android build-tools 34.0.0 (aapt2 and apksigner) are required." >&2
    exit 2
}

# Choose the package from the previous APK and require the exact same
# package for both files, even when both variants use a single signer.
previous_meta=$("$tools/aapt2" dump badging "$1" | sed -n '1p')
if [[ "$previous_meta" == "package: name='${package}.voice' versionCode="* ]]; then
    package+=.voice
fi

version() {
    local meta
    meta=$("$tools/aapt2" dump badging "$1" | sed -n '1p')
    [[ "$meta" =~ ^package:\ name=\'"$package"\'\ versionCode=\'([0-9]+)\' ]] || return 1
    printf '%s\n' "${BASH_REMATCH[1]}"
}

fingerprint() {
    local output values
    output=$("$tools/apksigner" verify --min-sdk-version 28 --max-sdk-version 28 --print-certs "$1") || return 1
    values=$(awk -F ': ' '/^Signer #[0-9]+ certificate SHA-256 digest:/ {print $2}' <<<"$output")
    [[ "$values" =~ ^[0-9a-fA-F]{64}$ ]] || return 1
    printf '%s\n' "${values,,}"
}

prev_v=$(version "$1") && next_v=$(version "$2") || {
    echo "Both APKs must use the official Eva UniFi package name." >&2
    exit 1
}
prev_fp=$(fingerprint "$1") && next_fp=$(fingerprint "$2") || {
    echo "Both APKs must have one verified Android 9 signing certificate." >&2
    exit 1
}
(( 10#$next_v > 10#$prev_v )) || {
    echo "Candidate versionCode must be greater than previous versionCode." >&2
    exit 1
}
[[ "$prev_fp" == "$next_fp" ]] || {
    echo "Signing certificates differ. Do not uninstall the existing Eva app." >&2
    exit 1
}
printf 'APK preflight passed: versionCode %s → %s, matching verified signer.\n' "$prev_v" "$next_v"

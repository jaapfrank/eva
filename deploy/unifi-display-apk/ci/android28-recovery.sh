#!/usr/bin/env bash
set -euo pipefail

MODULE="$GITHUB_WORKSPACE/deploy/unifi-display-apk"
BASE="${RUNNER_TEMP}/eva-unifi-legacy"
FIXTURE="$(mktemp -d)"
PKG=nl.jaapfrank.eva.display
AAPT="$ANDROID_HOME/build-tools/34.0.0/aapt2"
SDKMANAGER=$(find "$ANDROID_HOME/cmdline-tools" -type f -name sdkmanager -print -quit)
"$SDKMANAGER" "platforms;android-33" "build-tools;34.0.0"

# Build both disposable APKs with the same per-run debug signing material.
git -C "$GITHUB_WORKSPACE" worktree add --detach "$BASE" 27b30c4593c32691f6e64a3b369f0aedbefcdb0e
(cd "$BASE/deploy/unifi-display-apk" && gradle --no-daemon assembleDebug)
# Enable AndroidX only for the test APK; the distributable still has no runtime libraries.
(cd "$MODULE" && gradle --no-daemon -Pandroid.useAndroidX=true assembleDebug assembleDebugAndroidTest)
legacy="$BASE/deploy/unifi-display-apk/app/build/outputs/apk/debug/app-debug.apk"
candidate="$MODULE/app/build/outputs/apk/debug/app-debug.apk"
testapk="$MODULE/app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk"

meta() {
    "$AAPT" dump badging "$1" | sed -n '1p'
}
echo "Baseline: $(meta "$legacy")"
echo "Candidate: $(meta "$candidate")"
[[ "$(meta "$legacy")" == *"name='$PKG' versionCode='2'"* ]]
[[ "$(meta "$candidate")" == *"name='$PKG' versionCode='3'"* ]]
bash "$MODULE/verify-apk-upgrade.sh" "$legacy" "$candidate"
# Validate the negative path with a second disposable key; neither APK is deployed outside this runner.
keytool -genkeypair -keystore "$FIXTURE/other.p12" -storepass fixture-only -keypass fixture-only \
    -alias fixture -keyalg RSA -keysize 2048 -validity 1 -dname "CN=Emulator Test" >/dev/null 2>&1
"$ANDROID_HOME/build-tools/34.0.0/apksigner" sign --ks "$FIXTURE/other.p12" \
    --ks-pass pass:fixture-only --key-pass pass:fixture-only --out "$FIXTURE/wrong-signer.apk" "$candidate"
if bash "$MODULE/verify-apk-upgrade.sh" "$legacy" "$FIXTURE/wrong-signer.apk" >"$FIXTURE/preflight.log" 2>&1; then
    echo "Expected a different signer to be rejected." >&2
    exit 1
fi
grep -Fq 'Signing certificates differ.' "$FIXTURE/preflight.log"
echo "Verified: mismatched signer rejected without touching the emulator."

openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=10.0.2.2' \
    -addext 'subjectAltName=IP:10.0.2.2' -keyout "$FIXTURE/key.pem" -out "$FIXTURE/cert.pem" 2>/dev/null
python3 "$MODULE/ci/https_kiosk_fixture.py" "$FIXTURE" &
fixture_pid=$!
trap 'adb logcat -d -s EvaDisplay:W EvaFixture:I "*:S" || true; kill "$fixture_pid" 2>/dev/null || true' EXIT

adb install -g "$legacy"
adb shell run-as "$PKG" mkdir -p shared_prefs
adb shell "run-as $PKG sh -c 'cat > shared_prefs/eva_unifi_display_prefs.xml'" <<'PREFS'
<?xml version="1.0" encoding="utf-8" standalone="yes" ?>
<map><string name="stage_https_url">https://10.0.2.2:8766/?kiosk=1</string></map>
PREFS
adb shell am start -W -n "$PKG/.MainActivity"
for attempt in $(seq 1 30); do
    [[ ! -e "$FIXTURE/paired" ]] || break
    sleep 1
done
[[ -e "$FIXTURE/paired" ]]
touch "$FIXTURE/existing-session-only"
# The legacy WebView flushes cookies at onPageFinished; allow its callback to finish.
sleep 2
adb shell am force-stop "$PKG"
adb install -r "$candidate"
adb install -t "$testapk"
adb shell am instrument -w "$PKG.test/androidx.test.runner.AndroidJUnitRunner" | tee "$FIXTURE/test-result"
grep -Eq 'OK \(1 test\)' "$FIXTURE/test-result"

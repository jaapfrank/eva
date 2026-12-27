#!/usr/bin/env bash
# Bouwt `eva-unifi-connect-display.apk` via een schone Docker container (geen Android Studio nodig op Windows/Linux).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
OUT_APK="$SCRIPT_DIR/eva-unifi-connect-display.apk"
GRADLE_VERSION="8.5"

echo "[1/2] Eva UniFi Connect Display APK v2 testen en bouwen in Docker (Android API 28/33, arm64-v8a, 0 GMS)..."
docker run --rm \
  -v "$SCRIPT_DIR:/project/deploy/unifi-display-apk" \
  -v "$REPO_ROOT/src/eva/adapters/api:/project/src/eva/adapters/api:ro" \
  -v "$REPO_ROOT/native/eva-wake-wall/synthetic-hey-eva.pcm:/project/native/eva-wake-wall/synthetic-hey-eva.pcm:ro" \
  -v "eva-unifi-gradle-cache:/root/.gradle" \
  -w /project/deploy/unifi-display-apk \
  -e "GRADLE_VERSION=$GRADLE_VERSION" \
  ghcr.io/cirruslabs/android-sdk:33 \
  bash -lc '
    set -euo pipefail
    if ! command -v python3 >/dev/null; then apt-get update && apt-get install -y --no-install-recommends python3; fi
    GRADLE_BIN="$(command -v gradle || true)"
    if [ -z "$GRADLE_BIN" ]; then
      GRADLE_DIR="/root/.gradle/tools/gradle-${GRADLE_VERSION}"
      GRADLE_BIN="${GRADLE_DIR}/bin/gradle"
      if [ ! -x "$GRADLE_BIN" ]; then
        echo "  -> Gradle ${GRADLE_VERSION} eenmalig ophalen in Docker cache..."
        mkdir -p /root/.gradle/tools
        curl -fsSL "https://services.gradle.org/distributions/gradle-${GRADLE_VERSION}-bin.zip" -o /tmp/gradle.zip
        unzip -qo /tmp/gradle.zip -d /root/.gradle/tools
        rm -f /tmp/gradle.zip
      fi
    fi
    "$GRADLE_BIN" --no-daemon testDebugUnitTest assembleRelease
    cp app/build/outputs/apk/release/app-release.apk ./eva-unifi-connect-display.apk
  '

echo "[2/2] Klaar! Upload dit bestand in UniFi Connect -> UC-Display21 -> Display Mode: Android App:"
echo "      $OUT_APK"

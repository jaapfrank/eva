#!/usr/bin/env bash
# No private state, voice JS or authenticated school script in the APK shell.
set -euo pipefail
module="$(cd "$(dirname "$0")/.." && pwd)"
expected="$(mktemp -d)"
trap 'rm -f -- "$expected"/{wall.js,revision.txt,eva-wall-view.js,eva-wall-overlay.js}; rmdir "$expected"' EXIT
python3 -IB "$module/build-wall.py" "$expected"
for name in revision.txt wall.js eva-wall-view.js eva-wall-overlay.js; do
    cmp "$expected/$name" <(unzip -p "$1" "assets/wall/$name")
done
diff <(printf '%s\n' assets/wall/{eva-wall-overlay.js,eva-wall-view.js,revision.txt,wall.js}) \
    <(unzip -Z1 "$1" | grep '^assets/wall/' | LC_ALL=C sort)

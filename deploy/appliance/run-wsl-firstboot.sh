#!/usr/bin/env bash
# Keep a first-boot receipt outside the repo. Never replace an existing target.
set -euo pipefail

src="$(realpath -e -- "${1:?Eva source required}")"
target="${2:?Eva target required}"
mode="${3:?Eva installer mode required}"
parent="$(dirname -- "$target")"
name="$(basename -- "$target")"
state="$parent/.$name-firstboot"
receipt="$state/pending"

fail() {
  printf '%s\n' "$1" >&2
  exit 1
}

# The production parent is /opt; during tests an equally private temporary parent
# is used. Do not trust a sidecar or target under a writable or redirected parent.
[[ "$target" == /* && "$name" != "." && "$name" != ".." &&
   "$(realpath -e -- "$parent")" == "$parent" &&
   "$(stat -c '%u' -- "$parent")" == "$EUID" ]] || fail "Onveilige Eva-installatiemap."
parent_mode="$(stat -c '%a' -- "$parent")"
(( (8#$parent_mode & 0022) == 0 )) || fail "Onveilige Eva-installatiemap."

git_target() {
  GIT_OPTIONAL_LOCKS=0 git -c safe.directory="$target" -c core.fsmonitor=false -C "$target" "$@"
}

check_state() {
  [[ -d "$state" && ! -L "$state" && "$(stat -c '%u:%a' -- "$state")" == "$EUID:700" ]]
}

check_pending() {
  check_state &&
  [[ -d "$target" && ! -L "$target" && -d "$target/.git" && ! -L "$target/.git" &&
     -f "$receipt" && ! -L "$receipt" &&
     "$(stat -c '%u:%a:%h' -- "$receipt")" == "$EUID:600:1" &&
     "$(stat -c '%s' -- "$receipt")" -le 96 ]] || return 1
  local actual identity pending_sha extra boot path untracked active unsafe
  # Firstboot later hands the checkout to the appliance account. Never execute
  # that user-writable tree as root on a resume; this receipt covers the earlier
  # firstboot phase only. Refuse before invoking Git on the existing tree.
  unsafe="$(find "$target" \( -type d -o -type f \) \( ! -uid "$EUID" -o -perm /022 \) -print -quit)" || return 1
  [[ -z "$unsafe" ]] || return 1
  read -r identity pending_sha extra < "$receipt" || return 1
  [[ "$identity" =~ ^[0-9]+:[0-9]+$ && "$pending_sha" =~ ^[a-f0-9]{40}$ && -z "$extra" &&
     "$(stat -c '%d:%i' -- "$target")" == "$identity" ]] || return 1
  actual="$(git_target rev-parse --verify HEAD)" && [[ "$actual" == "$pending_sha" ]] || return 1
  path="$(git_target rev-parse --show-toplevel)" && [[ "$path" == "$target" ]] || return 1
  boot="$target/deploy/appliance/firstboot-install-eva.sh"
  [[ -f "$boot" && ! -L "$boot" ]] || return 1
  git_target diff --no-ext-diff --ignore-cr-at-eol --quiet HEAD -- || return 1
  untracked="$(git_target ls-files --others --exclude-standard)" && [[ -z "$untracked" ]] || return 1
  active="$(systemctl show --property=ActiveState --value eva2-appliance-wizard.service)" || return 1
  [[ "$active" == inactive || "$active" == failed ]]
}

case "$mode" in
  --check-resume)
    check_pending || fail "Geen verifieerbare onderbroken Eva-installatie om te hervatten."
    exit ;;
  --fresh)
    [[ ! -e "$target" && ! -L "$target" ]] || fail "Eva staat al op dit pad; niets overschreven."
    (umask 077; mkdir -m 700 -- "$state") 2>/dev/null || true ;;
  --resume) ;;
  *) fail "Onbekende Eva-installatiemodus." ;;
esac
check_state || fail "Ongeldige Eva-installatiestatus."
[[ ! -L "$state/lock" ]] || fail "Ongeldige Eva-installatievergrendeling."
saved_umask="$(umask)"
umask 077
exec 8>>"$state/lock"
umask "$saved_umask"
flock -xn 8 || fail "Een andere Eva-installatie is bezig."
if [[ "$mode" == --fresh ]]; then
  rm -f -- "$receipt" # Only stale metadata: the actual target was absent.
  bash "$src/deploy/appliance/stage-fresh-wsl-install.sh" "$src" "$target" --check-apt "$receipt"
else
  check_pending || fail "Geen verifieerbare onderbroken Eva-installatie om te hervatten."
fi

boot="$target/deploy/appliance/firstboot-install-eva.sh"
# Firstboot installs and checks actual service readiness before returning zero.
EVA_REPO_DIR="$target" bash "$boot" 8>&-
if [[ -f "$receipt" ]]; then
  read -r _ expected < "$receipt"
  actual="$(curl --fail --silent --noproxy "*" --max-time 5 http://127.0.0.1:8765/internal/v1/runtime/source-commit)"
  [[ "$actual" == "$expected" ]] || fail "Eva draait nog niet vanaf de verwachte bronversie."
  rm -f -- "$receipt"
fi

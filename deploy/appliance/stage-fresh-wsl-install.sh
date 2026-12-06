#!/usr/bin/env bash
# Stage a new copy beside the target; never overwrite existing Eva files.
set -euo pipefail

src="$(realpath -e -- "${1:?Eva source directory required}")"
target="${2:?Eva installation directory required}"
parent="$(dirname -- "$target")"
if [[ ! -d "$parent" || -e "$target" || -L "$target" ]]; then
  printf '%s\n' "Eva staat al op dit pad of het bovenliggende pad ontbreekt. Gebruik de updater of lokaal herstel; geen bestanden gewijzigd." >&2
  exit 1
fi
if [[ ! -f "$src/deploy/appliance/firstboot-install-eva.sh" ]]; then
  printf '%s\n' "Eva-installatiebron ontbreekt; geen bestanden gewijzigd." >&2
  exit 1
fi
if [[ "${3:-}" == "--check-apt" && ( $# -eq 3 || $# -eq 4 ) ]]; then
  # Treat unreachable Ubuntu package sources as a hard failure while the
  # final path is still absent. A later retry can follow the same route.
  if ! apt-get -o APT::Update::Error-Mode=any -o Acquire::Retries=1 \
    -o Acquire::http::Timeout=15 -o Acquire::https::Timeout=15 update; then
    printf '%s\n' "Ubuntu-pakketbronnen niet bereikbaar; de Eva-installatiemap is niet aangemaakt. Probeer opnieuw zodra het netwerk werkt." >&2
    exit 1
  fi
elif [[ $# -ne 2 ]]; then
  printf '%s\n' "Onbekende optie voor Eva-installatie." >&2
  exit 2
fi
if ! command -v git >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update && apt-get install -y git
fi
staged="$(mktemp -d -- "$parent/.eva-fresh.XXXXXXXX")"
trap 'rm -rf -- "$staged"' EXIT

if [[ -e "$src/.git" ]]; then
  # The source checkout is read-only. Check out its exact committed tree, not
  # local work, not a mutable remote ref, and never run a checkout hook.
  origin="$(git -c safe.directory="$src" -C "$src" remote get-url origin 2>/dev/null || true)"
  git -c safe.directory="$src" -c core.hooksPath=/dev/null clone --no-hardlinks --branch main \
    --config core.autocrlf=false -- "$src" "$staged"
  git -C "$staged" remote set-url origin "${origin:-https://github.com/jaapfrank/eva.git}"
else
  # Exported USB/ZIP trees remain directly installable without an extra fetch.
  tar -C "$src" --exclude='.git' --exclude='deploy/appliance/eva-usb-output' \
    --exclude='__pycache__' --exclude='.pytest_cache' --exclude='*.egg-info' -cf - . |
    tar -C "$staged" -xf -
  find "$staged" -type f -name '*.sh' -exec sed -i 's/\r$//' {} +
fi
for entry in firstboot-install-eva.sh update-eva.sh; do
  [[ -f "$staged/deploy/appliance/$entry" && ! -L "$staged/deploy/appliance/$entry" ]]
done
# The wrapper supplies a receipt under its private locked state directory.
# Record the Git tree and the inode before moving the directory; an interruption
# immediately after publication must not lose the identity of this checkout.
pending="${4:-}"
if [[ -n "$pending" && -d "$staged/.git" ]]; then
  [[ "$pending" == "$parent/.$(basename -- "$target")-firstboot/pending" &&
     -d "${pending%/*}" && ! -L "${pending%/*}" &&
     "$(stat -c '%u:%a' -- "${pending%/*}")" == "$EUID:700" ]]
  head="$(git -C "$staged" rev-parse --verify HEAD)"
  [[ "$head" =~ ^[a-f0-9]{40}$ ]]
  draft="$(mktemp -- "${pending}.XXXXXXXX")"
  printf '%s %s\n' "$(stat -c '%d:%i' -- "$staged")" "$head" > "$draft"
  mv -fT -- "$draft" "$pending"
fi
# Refuse a concurrent installation that appeared during staging as well.
mv -nT -- "$staged" "$target"
if [[ -e "$staged" ]]; then
  [[ -z "$pending" ]] || rm -f -- "$pending"
  printf '%s\n' "Er is intussen een installatie verschenen; geen bestanden overschreven." >&2
  exit 1
fi
printf '%s\n' "Eva-bron klaargezet zonder bestaande bestanden te overschrijven."

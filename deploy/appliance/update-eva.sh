#!/usr/bin/env bash
# Eva 1-Klik Updater voor Ubuntu Appliance (/opt/eva2) en WSL2
set -euo pipefail

SKIP_WIZARD_RESTART=0
CHECK_SOURCE_ONLY=0
CHECK_READINESS_ONLY=0
CHECK_RELEASE_ONLY=0
GUARDED_ASSETS_ONLY=0
CUSTOM_REPO=""
for arg in "$@"; do
  case "$arg" in
    --skip-wizard-restart) SKIP_WIZARD_RESTART=1 ;;
    --check-source-only) CHECK_SOURCE_ONLY=1 ;;
    --check-readiness-only) CHECK_READINESS_ONLY=1 ;;
    --check-release-only) CHECK_RELEASE_ONLY=1 ;;
    --guarded-assets-only) GUARDED_ASSETS_ONLY=1 ;;
    -*) printf 'Onbekende updateroptie: %s\n' "$arg" >&2; exit 2 ;;
    *) if [ -n "$CUSTOM_REPO" ]; then echo "Geef hoogstens één Eva-map op." >&2; exit 2; fi
       CUSTOM_REPO="$arg" ;;
  esac
done

if [ "$GUARDED_ASSETS_ONLY" -eq 1 ] &&
   { [ "$CHECK_RELEASE_ONLY" -eq 1 ] || [ "$CHECK_READINESS_ONLY" -eq 1 ] ||
     [ "$CHECK_SOURCE_ONLY" -eq 1 ] || [ "$SKIP_WIZARD_RESTART" -eq 1 ] || [ -n "$CUSTOM_REPO" ]; }; then
  echo "Gebruik --guarded-assets-only zonder andere opties of werkmap." >&2
  exit 2
fi

REPO_URL="${EVA_REPO_URL:-https://github.com/jaapfrank/eva.git}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_REPO="$(cd "$SCRIPT_DIR/../.." 2>/dev/null && pwd || echo /opt/eva2)"

# EVA_SAFE_FAST_FORWARD_V3: this updater never forcibly replaces a checkout.
eva_git() {
  local -a command=(git -c "safe.directory=$EVA_REPO_DIR" -c core.hooksPath=/dev/null
    -c core.fsmonitor=false -C "$EVA_REPO_DIR")
  if [ "$(id -u)" -eq 0 ] && [ "${EVA_USER:-root}" != root ]; then
    runuser -u "$EVA_USER" -- "${command[@]}" "$@"
  else
    "${command[@]}" "$@"
  fi
}

update_abort() {
  printf 'Eva niet bijgewerkt: %s\n' "$1" >&2
  if [ "${GUARDED_ASSETS_ONLY:-0}" -eq 1 ]; then
    exit 2
  fi
  exit 1
}

check_source() {
  local repo_top branch dirty
  repo_top="$(eva_git rev-parse --show-toplevel)" || update_abort "geen bruikbare Git-werkmap; bestaande bestanden blijven staan."
  [ "$(cd "$repo_top" && pwd -P)" = "$(cd "$EVA_REPO_DIR" && pwd -P)" ] || update_abort "kies de hoofdmap van Eva."
  branch="$(eva_git symbolic-ref --quiet --short HEAD)" || update_abort "de werkmap staat niet op de branch main."
  [ "$branch" = main ] || update_abort "de werkmap staat niet op de branch main."
  dirty="$(eva_git status --porcelain --untracked-files=normal)" || update_abort "lokale Git-status is onbekend."
  [ -z "$dirty" ] || update_abort "lokale wijzigingen of nieuwe bestanden blijven behouden; gebruik een schone werkmap."
  BEFORE_SHA="$(eva_git rev-parse --verify HEAD)" || update_abort "geen bestaande Git-versie; laat de installatie eerst veilig migreren."
}

plan_source_update() {
  check_source
  GIT_TERMINAL_PROMPT=0 eva_git fetch --no-tags --quiet origin refs/heads/main:refs/remotes/origin/main ||
    update_abort "GitHub-main kon niet veilig worden opgehaald."
  AFTER_SHA="$(eva_git rev-parse --verify refs/remotes/origin/main)" || update_abort "de nieuwe Git-versie ontbreekt."
  eva_git merge-base --is-ancestor "$BEFORE_SHA" "$AFTER_SHA" ||
    update_abort "lokale en externe geschiedenis wijken af; lokale commits blijven behouden."
}

# Embedded so a staged or installed updater can verify *before* running candidate code.
verify_official_release() {
  python3 -I - "$1" <<'EVA_RELEASE_EVIDENCE_PY'
"""Public GitHub CI evidence for an exact, official Eva update commit."""

from __future__ import annotations

from http.client import HTTPException
import json
import re
import sys
from urllib.request import Request, urlopen

REPOSITORY_ID = 1324970870
WORKFLOW_ID = 437066570
API = "https://api.github.com/repos/jaapfrank/eva/actions/workflows/437066570/runs"
HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "Eva-appliance-updater",
}
MAX_BYTES = 1_048_576


class ReleaseEvidenceError(RuntimeError):
    """The candidate has no trustworthy, successful release check."""


def _query(sha: str) -> str:
    if re.fullmatch(r"[a-f0-9]{40}", sha) is None:
        raise ReleaseEvidenceError("De kandidaatversie is geen geldige volledige Git-SHA.")
    return f"{API}?branch=main&event=push&head_sha={sha}&per_page=10"


def _repo_id(value: object) -> int | None:
    candidate = value.get("id") if isinstance(value, dict) else None
    return candidate if type(candidate) is int else None


def verified_run(payload: object, sha: str) -> int:
    """Find the newest matching push run and require that it was successful."""
    runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
    if not isinstance(runs, list) or not runs or len(runs) > 10:
        raise ReleaseEvidenceError("Geen controleerbare GitHub-test voor deze Eva-versie.")
    matched = [
        item for item in runs if isinstance(item, dict)
        and type(item.get("workflow_id")) is int and item["workflow_id"] == WORKFLOW_ID
        and _repo_id(item.get("repository")) == REPOSITORY_ID
        and _repo_id(item.get("head_repository")) == REPOSITORY_ID
        and item.get("head_sha") == sha and item.get("head_branch") == "main"
        and item.get("event") == "push"
    ]
    if not matched or any(
        type(run.get(key)) is not int or run[key] <= 0
        for run in matched for key in ("run_number", "run_attempt", "id")
    ):
        raise ReleaseEvidenceError("Geen controleerbare GitHub-test voor deze Eva-versie.")
    run = max(matched, key=lambda row: (row["run_number"], row["run_attempt"], row["id"]))
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        raise ReleaseEvidenceError("De GitHub-test voor deze Eva-versie is nog niet groen.")
    return run["id"]


def require_green_release(sha: str) -> int:
    url = _query(sha)
    try:
        with urlopen(Request(url, headers=HEADERS), timeout=8) as response:
            if response.status != 200 or response.geturl() != url:
                raise ReleaseEvidenceError("Het adres van de GitHub-testcontrole is gewijzigd.")
            raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ReleaseEvidenceError("De GitHub-testcontrole kan niet veilig worden gelezen.")
        payload = json.loads(raw)
    except (OSError, ValueError, HTTPException) as error:
        raise ReleaseEvidenceError("De GitHub-testcontrole is niet bereikbaar of onleesbaar.") from error
    return verified_run(payload, sha)


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2:
            raise ReleaseEvidenceError("Geef precies één volledige Git-SHA op.")
        run_id = require_green_release(sys.argv[1])
    except ReleaseEvidenceError as error:
        print(error, file=sys.stderr)
        raise SystemExit(1) from None
    print(f"Officiële GitHub-test {run_id} is groen.")
EVA_RELEASE_EVIDENCE_PY
}

# EVA_RUNTIME_READINESS_BEGIN
local_endpoint_returns_ok() {
  local url="$1" code
  code="$(curl -q -fsS --noproxy '*' --max-time 2 --output /dev/null --write-out '%{http_code}' "$url" 2>/dev/null)" ||
    return 1
  [ "$code" = 200 ]
}

local_entrypoints_ready() {
  # /healthz only proves the server is alive. Never mark an unavailable Core as verified.
  local_endpoint_returns_ok http://127.0.0.1:44710/readyz &&
    local_endpoint_returns_ok http://127.0.0.1:8765/pair
}

source_commit_matches() {
  local port="$1" expected="$2" observed
  [[ "$expected" =~ ^[0-9a-f]{40}$ ]] || return 1
  observed="$(curl -q -fsS --noproxy '*' --max-time 1 --write-out '\n%{http_code}' \
    "http://127.0.0.1:$port/internal/v1/runtime/source-commit" 2>/dev/null)" || return 1
  [ "$observed" = "$expected"$'\n200' ]
}

updated_entrypoints_ready() {
  local expected="$1" wizard_deferred="$2"
  local_entrypoints_ready &&
    source_commit_matches 44710 "$expected" &&
    { [ "$wizard_deferred" -eq 1 ] || source_commit_matches 8765 "$expected"; }
}
# EVA_RUNTIME_READINESS_END

if [ "$CHECK_RELEASE_ONLY" -eq 1 ]; then
  [ "$CHECK_SOURCE_ONLY" -eq 0 ] && [ "$CHECK_READINESS_ONLY" -eq 0 ] && [ -n "$CUSTOM_REPO" ] ||
    { echo "Gebruik --check-release-only met één volledige Git-SHA." >&2; exit 2; }
  verify_official_release "$CUSTOM_REPO"
  exit $?
fi

if [ "$CHECK_READINESS_ONLY" -eq 1 ]; then
  [ "$CHECK_SOURCE_ONLY" -eq 0 ] && [ -z "$CUSTOM_REPO" ] ||
    { echo "Gebruik --check-readiness-only zonder andere voorcontrole of map." >&2; exit 2; }
  if local_entrypoints_ready; then
    echo "Eva Core is gebruiksklaar en de lokale koppelpagina reageert."
    exit 0
  fi
  echo "Eva Core is niet gebruiksklaar of de lokale koppelpagina is niet beschikbaar." >&2
  exit 1
fi

if [ "$CHECK_SOURCE_ONLY" -eq 1 ]; then
  [ -n "$CUSTOM_REPO" ] && [ -d "$CUSTOM_REPO" ] || { echo "Geef voor --check-source-only eerst de Eva-map op." >&2; exit 2; }
  EVA_REPO_DIR="$(cd "$CUSTOM_REPO" && pwd -P)"
  plan_source_update
  printf 'Git-voorcontrole geslaagd: %s -> %s. Geen werkbestanden of services gewijzigd.\n' "$BEFORE_SHA" "$AFTER_SHA"
  exit 0
fi

# EVA_REQUIRED_RESTART_BEGIN
required_restart() {
  local unit="$1"
  if ! systemctl restart "$unit"; then
    printf 'Herstart van %s niet bevestigd. Geen gezonde update gemarkeerd.\n' "$unit" >&2
    exit 1
  fi
}
# EVA_REQUIRED_RESTART_END

# EVA_UPDATE_LOCK_BEGIN
acquire_appliance_update_lock() {
  local lock_path="$1"
  exec 9>>"$lock_path" || return 1
  flock -n 9
}
# EVA_UPDATE_LOCK_END

[ "$(id -u)" -eq 0 ] || update_abort "start de installatie-updater als beheerder; voorcontroles kunnen zonder sudo."
install -d -m 0700 -o root -g root /run/eva2-updater ||
  update_abort "de veilige updater-map is niet bereikbaar."
acquire_appliance_update_lock /run/eva2-updater/install.lock ||
  update_abort "een andere update loopt al of de updatevergrendeling is niet bereikbaar."

# Detecteer uit de draaiende systemd-service uit welke map Eva écht draait (/opt/eva2 vs /mnt/c/...)
SVC_REPO=""
EVA_USER="root"
if [ -f /etc/systemd/system/eva2-appliance-wizard.service ]; then
  SVC_USER="$(grep -E '^User=' /etc/systemd/system/eva2-appliance-wizard.service | head -n1 | cut -d= -f2 | tr -d ' \r' || true)"
  if [ -n "$SVC_USER" ]; then
    EVA_USER="$SVC_USER"
  fi
  SVC_WD="$(grep -E '^WorkingDirectory=' /etc/systemd/system/eva2-appliance-wizard.service | head -n1 | cut -d= -f2 | tr -d ' \r' || true)"
  if [ -n "$SVC_WD" ] && [ -d "$SVC_WD" ]; then
    SVC_REPO="$SVC_WD"
  fi
fi
EVA_GROUP="$(id -gn "$EVA_USER" 2>/dev/null || echo "$EVA_USER")"

if [ -n "$SVC_REPO" ]; then
  EVA_REPO_DIR="$SVC_REPO"
elif [ -d "/opt/eva2" ]; then
  EVA_REPO_DIR="/opt/eva2"
elif [ -n "$CUSTOM_REPO" ] && [ -d "$CUSTOM_REPO" ]; then
  EVA_REPO_DIR="$CUSTOM_REPO"
else
  EVA_REPO_DIR="$DEFAULT_REPO"
fi

# EVA_NATIVE_ASSET_TRANSACTION_BEGIN
approved_asset_changes() {
  local before="$1" candidate="$2" changes status path
  changes="$(eva_git diff --name-status --no-renames "$before" "$candidate" --)" || return 1
  [ -n "$changes" ] || return 1
  while IFS=$'\t' read -r status path; do
    [ "$status" = M ] || return 1
    case "$path" in
      src/eva/adapters/api/dashboard_static/index.html|\
      src/eva/adapters/api/dashboard_static/eva-voice.js|\
      src/eva/adapters/api/dashboard_static/eva-wall-overlay.js|\
      src/eva/adapters/api/dashboard_static/vad-worklet.js) ;;
      *) return 1 ;;
    esac
    # Fixed paths, regular text file both before and after. No additions,
    # removals, symlinks, executable replacements, or runtime contract changes.
    [[ "$(eva_git ls-tree "$before" -- "$path")" == "100644 blob "* ]] &&
      [[ "$(eva_git ls-tree "$candidate" -- "$path")" == "100644 blob "* ]] || return 1
  done <<< "$changes"
}

await_appliance_version() {
  local expected="$1" retain_wizard="${2:-}" attempt
  for ((attempt=0; attempt<20; attempt++)); do
    if local_entrypoints_ready && source_commit_matches 44710 "$expected" &&
      source_commit_matches 8765 "${retain_wizard:-$expected}"; then
      return 0
    fi
    sleep 1
  done
  return 1
}

native_repository_matches() (
  check_source
  [ "$BEFORE_SHA" = "$1" ]
)

restore_native_assets() {
  local before="$1" candidate="$2" core_touched="$3" wizard_touched="$4"
  native_repository_matches "$candidate" || return 1
  # Two-tree checkout refuses worktree conflicts. Separately compare and
  # swap the main ref so a concurrent commit is never overwritten.
  eva_git read-tree -m -u "$candidate" "$before" || return 1
  eva_git update-ref -m "Eva guarded assets rollback" refs/heads/main "$before" "$candidate" || return 1
  native_repository_matches "$before" || return 1
  if [ "$core_touched" -eq 1 ]; then
    systemctl restart eva2-local-core.service || return 1
  fi
  if [ "$wizard_touched" -eq 1 ]; then
    systemctl restart eva2-appliance-wizard.service || return 1
  fi
  await_appliance_version "$before"
}

apply_native_assets_transaction() {
  local before="$1" candidate="$2" wizard_touched=0
  if [ "$before" = "$candidate" ]; then
    await_appliance_version "$before" || return 2
    echo "Eva-assets draaien al op deze geverifieerde versie."
    return 0
  fi
  approved_asset_changes "$before" "$candidate" ||
    { echo "Geweigerd: deze release bevat meer dan bestaande dashboardbestanden." >&2; return 2; }
  await_appliance_version "$before" ||
    { echo "Geweigerd: de exacte vorige Core en Wizard zijn niet gereed." >&2; return 2; }
  native_repository_matches "$before" || return 2
  if ! eva_git merge --ff-only --no-overwrite-ignore --quiet "$candidate"; then
    if restore_native_assets "$before" "$candidate" 0 0; then
      echo "Overgang niet bevestigd; vorige Eva-versie draait ongewijzigd." >&2
      return 1
    fi
    return 2
  fi
  if systemctl restart eva2-local-core.service && await_appliance_version "$candidate" "$before"; then
    wizard_touched=1
    if systemctl restart eva2-appliance-wizard.service && await_appliance_version "$candidate"; then
      printf 'Eva dashboardassets op %.12s geverifieerd.\n' "$candidate"
      return 0
    fi
  fi
  if restore_native_assets "$before" "$candidate" 1 "$wizard_touched"; then
    printf 'Kandidaat afgewezen; exacte vorige Eva-versie %.12s draait weer.\n' "$before" >&2
    return 1
  fi
  echo "Kandidaat afgewezen; herstel van de vorige versie kon niet worden bevestigd." >&2
  return 2
}
# EVA_NATIVE_ASSET_TRANSACTION_END

if [ "$GUARDED_ASSETS_ONLY" -eq 1 ]; then
  [ "$SVC_REPO" = /opt/eva2 ] && [ "$(cd "$SVC_REPO" && pwd -P)" = /opt/eva2 ] ||
    update_abort "de assetmodus vereist een standaard native Git-installatie onder /opt/eva2."
  for unit in eva2-local-core.service eva2-appliance-wizard.service; do
    unit_dir="$(systemctl show --property=WorkingDirectory --value "$unit")" &&
      unit_dropins="$(systemctl show --property=DropInPaths --value "$unit")" &&
      [ "$unit_dir" = /opt/eva2 ] && [ -z "$unit_dropins" ] ||
      update_abort "de assetmodus ondersteunt alleen standaard Core- en Wizard-services."
  done
  plan_source_update
  verify_official_release "$AFTER_SHA" || update_abort "de kandidaat heeft geen bevestigde groene GitHub-test."
  apply_native_assets_transaction "$BEFORE_SHA" "$AFTER_SHA"
  exit $?
fi

echo "==> Eva bijwerken in $EVA_REPO_DIR..."

EVA_VENV="/home/$EVA_USER/.venvs/eva"
if [ ! -x "$EVA_VENV/bin/python" ] && [ -x /opt/eva2/.venv/bin/python ]; then
  EVA_VENV=/opt/eva2/.venv
fi
EVA_PY="$EVA_VENV/bin/python"
[ -x "$EVA_PY" ] || update_abort "de virtuele Eva-omgeving ontbreekt."

runtime_stage() {
  local mode="$1"
  # ARM appliances build locally. Older images may predate the toolchain.
  if [[ "$mode" == prepare && $(uname -m) != x86_64 ]] &&
      ! command -v cargo >/dev/null && [ ! -x "/home/$EVA_USER/.cargo/bin/cargo" ]; then
    DEBIAN_FRONTEND=noninteractive apt-get install -y rustup build-essential >&2 || return 1
  fi
  shift
  eva_git show "$AFTER_SHA:deploy/appliance/stage-runtime-dependencies.py" |
    runuser -u "$EVA_USER" -- env PATH="/home/$EVA_USER/.local/bin:/usr/local/bin:/usr/bin:/bin" \
      python3 -I - "$mode" "$EVA_VENV" "$@"
}

# Windows werkt de /mnt-map zelf bij. Controleer haar wel voordat services
# of systeembestanden worden aangepast, zonder een tweede trage fetch te doen.
case "$EVA_REPO_DIR" in
  /mnt/*)
    check_source
    AFTER_SHA="$BEFORE_SHA"
    # The Windows working tree may already have advanced outside this process.
    verify_official_release "$AFTER_SHA" || update_abort "de Windows-bron heeft geen bevestigde groene GitHub-test."
    previous_venv="$(runtime_stage prepare "$EVA_REPO_DIR" "$AFTER_SHA")" ||
      update_abort "de nieuwe Python- en Rust-omgeving kon niet worden voorbereid."
    ;;
  *)
    plan_source_update
    verify_official_release "$AFTER_SHA" || update_abort "de kandidaat heeft geen bevestigde groene GitHub-test."
    planned_before="$BEFORE_SHA"
    check_source
    [ "$BEFORE_SHA" = "$planned_before" ] || update_abort "de lokale versie veranderde tijdens de voorcontrole."
    # A pinned installation checks the exact base ref before loading its
    # modules. A fast-forward alone would disable them even for a docs edit.
    for unit in eva2-local-core.service eva2-local-worker.service eva2-appliance-wizard.service; do
        settings="$(systemctl show --property=Environment --value "$unit")" ||
          update_abort "de actieve versie van $unit kon niet worden gecontroleerd."
        main_pid="$(systemctl show --property=MainPID --value "$unit")" ||
          update_abort "de actieve service $unit kon niet worden gecontroleerd."
        if [[ "$settings" == *EVA_CHARACTER_VOICE_OVERLAY=* ]] ||
           { [[ "$main_pid" =~ ^[1-9][0-9]*$ ]] && grep -zq '^EVA_CHARACTER_VOICE_OVERLAY=' "/proc/$main_pid/environ"; } ||
           { [ -f /var/lib/eva2-local/runtime.env ] && grep -q '^EVA_CHARACTER_VOICE_OVERLAY=' /var/lib/eva2-local/runtime.env; }; then
          if [ "$BEFORE_SHA" = "$AFTER_SHA" ]; then
            echo "De basisversie is actueel. De lokale uitbreidingen blijven actief."
            exit 0
          fi
          update_abort "de lokale uitbreidingen horen bij de huidige versie. Werk de basis en uitbreidingen samen bij."
        fi
    done
    previous_venv="$(runtime_stage prepare "$EVA_REPO_DIR" "$AFTER_SHA")" ||
      update_abort "de nieuwe Python- en Rust-omgeving kon niet worden voorbereid."
    eva_git merge --ff-only --no-overwrite-ignore --quiet "$AFTER_SHA" || {
      if [ -n "$previous_venv" ]; then runtime_stage rollback "$previous_venv"; fi
      update_abort "de nieuwe versie kon niet zonder overschrijven worden samengevoegd."
    }
    if [ "$(id -u)" -eq 0 ] && [ "$EVA_USER" != "root" ]; then
      chown -R "$EVA_USER:$EVA_GROUP" "$EVA_REPO_DIR" 2>/dev/null || true
    fi
    ;;
esac

# Installeer/ververs /usr/local/bin/update-eva en sudoers wanneer we als root draaien
if [ "$(id -u)" -eq 0 ]; then
  if [ -f "$EVA_REPO_DIR/deploy/appliance/update-eva.sh" ]; then
    install -m 0755 "$EVA_REPO_DIR/deploy/appliance/update-eva.sh" /usr/local/bin/update-eva
  fi
  if [ "$EVA_USER" != "root" ] && [ -d /etc/sudoers.d ]; then
    cat > /etc/sudoers.d/eva2-appliance << EOF
Cmnd_Alias EVA2_ADMIN_CMDS = /usr/local/bin/update-eva, \\
  /usr/bin/systemctl start eva2-local-core.service, /usr/bin/systemctl stop eva2-local-core.service, /usr/bin/systemctl restart eva2-local-core.service, /usr/bin/systemctl status eva2-local-core.service, /usr/bin/systemctl is-active eva2-local-core.service, /usr/bin/systemctl reset-failed eva2-local-core.service, \\
  /usr/bin/systemctl start eva2-appliance-wizard.service, /usr/bin/systemctl stop eva2-appliance-wizard.service, /usr/bin/systemctl restart eva2-appliance-wizard.service, /usr/bin/systemctl status eva2-appliance-wizard.service, /usr/bin/systemctl is-active eva2-appliance-wizard.service, /usr/bin/systemctl reset-failed eva2-appliance-wizard.service, \\
  /usr/bin/systemctl start eva2-local-worker.service, /usr/bin/systemctl stop eva2-local-worker.service, /usr/bin/systemctl restart eva2-local-worker.service, /usr/bin/systemctl status eva2-local-worker.service, /usr/bin/systemctl is-active eva2-local-worker.service, /usr/bin/systemctl reset-failed eva2-local-worker.service, \\
  /usr/bin/systemctl start eva2-local-owner.service, /usr/bin/systemctl stop eva2-local-owner.service, /usr/bin/systemctl restart eva2-local-owner.service, /usr/bin/systemctl status eva2-local-owner.service, /usr/bin/systemctl is-active eva2-local-owner.service, /usr/bin/systemctl reset-failed eva2-local-owner.service, \\
  /usr/bin/systemctl start eva2-local-model-lease.service, /usr/bin/systemctl stop eva2-local-model-lease.service, /usr/bin/systemctl restart eva2-local-model-lease.service, /usr/bin/systemctl status eva2-local-model-lease.service, /usr/bin/systemctl is-active eva2-local-model-lease.service, /usr/bin/systemctl reset-failed eva2-local-model-lease.service
$EVA_USER ALL=(root) NOPASSWD: EVA2_ADMIN_CMDS
EOF
    chmod 0440 /etc/sudoers.d/eva2-appliance
  fi

  # Synchroniseer Python .pth koppeling (verwijder eventuele oude statische site-packages/eva kopie + .pyc cache!)
  if [ -n "$EVA_PY" ]; then
    SITE_PKGS="$("$EVA_PY" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])' 2>/dev/null || true)"
    if [ -n "$SITE_PKGS" ] && [ -d "$SITE_PKGS" ]; then
      rm -rf "$SITE_PKGS/eva" "$SITE_PKGS"/eva2_living_core-*.dist-info 2>/dev/null || true
      printf '%s/src\n%s\n' "$EVA_REPO_DIR" "$EVA_REPO_DIR" > "$SITE_PKGS/eva2_local.pth"
      if [ "$EVA_USER" != "root" ]; then
        chown "$EVA_USER:$EVA_GROUP" "$SITE_PKGS/eva2_local.pth" 2>/dev/null || true
      fi
    fi
  fi
  case "$EVA_REPO_DIR" in
    /mnt/*) ;;
    *) find "$EVA_REPO_DIR/src" -type d -name '__pycache__' -prune -exec rm -rf {} + 2>/dev/null || true ;;
  esac

  # Apply pending migrations before restarting a configured appliance.
  if [ -f /var/lib/eva2-local/runtime.env ]; then
    dsn_file=$(sed -n 's/^EVA_DATABASE_DSN_FILE=//p' /var/lib/eva2-local/runtime.env)
    if [ -n "$dsn_file" ]; then
      runuser -u "$EVA_USER" -- env -u EVA_DATABASE_DSN EVA_DATABASE_DSN_FILE="$dsn_file" \
        PYTHONPATH="$EVA_REPO_DIR/src" "$EVA_PY" -BsP -m eva.operations.install_schema \
        --alembic-ini "$EVA_REPO_DIR/deploy/alembic.ini" >/dev/null 2>&1 ||
        update_abort "de database kon niet worden bijgewerkt of gecontroleerd. De diensten zijn niet herstart."
    fi
  fi

  # Zorg dat eva2-local-worker.service aanwezig is op oudere installaties
  if [ ! -f /etc/systemd/system/eva2-local-worker.service ] && [ -x "$EVA_PY" ] && [ -d /var/lib/eva2-local ]; then
    cat > /etc/systemd/system/eva2-local-worker.service << EOFW
[Unit]
Description=Eva2 local Delegated Research & Digital Worker
After=network.target docker.service eva2-local-core.service
Wants=eva2-local-core.service

[Service]
User=$EVA_USER
Group=eva-runtime
WorkingDirectory=$EVA_REPO_DIR
EnvironmentFile=/var/lib/eva2-local/runtime.env
ExecCondition=/usr/bin/grep -qx EVA_DELEGATED_WORK_ENABLED=true /var/lib/eva2-local/runtime.env
Environment=EVA_DELEGATED_WORK_HEALTH_HOST=127.0.0.1 EVA_DELEGATED_WORK_HEALTH_PORT=44718
ExecStart=$EVA_VENV/bin/eva-worker-rs --python $EVA_PY
KillMode=control-group
TimeoutStopSec=25
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOFW
    systemctl daemon-reload 2>/dev/null || true
    systemctl enable eva2-local-worker.service 2>/dev/null || true
  fi

  # Waarborg op bestaande installaties altijd KillMode=control-group en nette SIGTERM-drain (geen wees-codex-processen!)
  NEED_DAEMON_RELOAD=0
  for cg_svc in eva2-local-core.service eva2-local-worker.service eva2-appliance-wizard.service; do
    if [ -f "/etc/systemd/system/$cg_svc" ] && [ ! -f "/etc/systemd/system/$cg_svc.d/10-clean-cgroup.conf" ]; then
      mkdir -p "/etc/systemd/system/$cg_svc.d"
      cat > "/etc/systemd/system/$cg_svc.d/10-clean-cgroup.conf" << EOFCG
[Service]
KillMode=control-group
TimeoutStopSec=25
EOFCG
      NEED_DAEMON_RELOAD=1
    fi
  done
  if [ "$NEED_DAEMON_RELOAD" -eq 1 ]; then
    systemctl daemon-reload 2>/dev/null || true
  fi
  # Ruim eventuele verweesde codex app-server processen (PPID=1) op uit oudere runs
  ps -eo pid=,ppid=,args= 2>/dev/null | awk '$2 == 1 && /codex app-server/ { print $1 }' | xargs -r kill -TERM 2>/dev/null || true

  # Bouw of download de native Rust edge-daemon (`eva-edge-rs`) & DSP-bibliotheek (`libeva_native_rs.so`) — fail-loud (#14, #68)
  if [ -f "$EVA_REPO_DIR/native/Cargo.toml" ]; then
    NATIVE_SRC_SHA="$(
      for nf in \
        native/Cargo.toml \
        native/Cargo.lock \
        native/eva-edge-rs/Cargo.toml \
        native/eva-edge-rs/src/main.rs \
        native/eva-edge-rs/src/wake_worker.rs \
        native/eva-native-rs/Cargo.toml \
        native/eva-native-rs/src/lib.rs; do
        printf '%s:' "$nf"
        tr -d '\r' < "$EVA_REPO_DIR/$nf" | sha256sum | awk '{print $1}'
      done | sha256sum | awk '{print $1}'
    )"
    INSTALLED_SHA="$(cat /usr/local/lib/eva2/native-src.sha256 2>/dev/null | tr -d ' \r\n' || true)"

    if [ -x /usr/local/bin/eva-edge-rs ] && [ -f /usr/local/lib/eva2/libeva_native_rs.so ] && [ "$INSTALLED_SHA" = "$NATIVE_SRC_SHA" ]; then
      echo "==> [Rust Edge] Binaries zijn al actueel (${NATIVE_SRC_SHA:0:12})."
      ln -sf /usr/local/lib/eva2/libeva_native_rs.so /usr/local/lib/libeva_native_rs.so 2>/dev/null || true
    else
      RUST_READY=0
      # Poging 1: Download voorgebouwde Linux x86_64 binaries + SHA256SUMS (<1s, geen cargo/gcc nodig!)
      if [ "$(uname -m)" = "x86_64" ]; then
        TMP_DL="$(mktemp -d /tmp/eva-rust-dl.XXXXXX)"
        chmod 0755 "$TMP_DL"
        # Poging 1a: Geauthenticeerde git-fetch van 1-commit orphan branch `origin/rust-edge-dist` (werkt op private repo zonder gh/cargo!)
        if command -v git >/dev/null 2>&1; then
          ORIGIN_URL="$(git -c safe.directory="$EVA_REPO_DIR" -C "$EVA_REPO_DIR" remote get-url origin 2>/dev/null || echo "$REPO_URL")"
          mkdir -p "$TMP_DL/git"
          git -C "$TMP_DL/git" init -q
          DIST_FETCHED=0
          if env GIT_TERMINAL_PROMPT=0 git -C "$TMP_DL/git" fetch --depth=1 --quiet "$ORIGIN_URL" refs/heads/rust-edge-dist 2>/dev/null; then
            DIST_FETCHED=1
          elif [ "$EVA_USER" != "root" ]; then
            chown -R "$EVA_USER:$EVA_GROUP" "$TMP_DL/git"
            if sudo -u "$EVA_USER" env GIT_TERMINAL_PROMPT=0 git -C "$TMP_DL/git" fetch --depth=1 --quiet "$ORIGIN_URL" refs/heads/rust-edge-dist 2>/dev/null; then
              DIST_FETCHED=1
            fi
          fi
          if [ "$DIST_FETCHED" -eq 1 ]; then
            git -c safe.directory="$TMP_DL/git" -C "$TMP_DL/git" show FETCH_HEAD:SHA256SUMS > "$TMP_DL/SHA256SUMS" 2>/dev/null || true
            if grep -q "native_src_sha256=$NATIVE_SRC_SHA" "$TMP_DL/SHA256SUMS" 2>/dev/null; then
              echo "==> [Rust Edge] Voorgebouwde x86_64 bundel uit origin/rust-edge-dist ophalen & SHA-256 verifiëren (${NATIVE_SRC_SHA:0:12})..."
              git -c safe.directory="$TMP_DL/git" -C "$TMP_DL/git" show FETCH_HEAD:eva-rust-linux-x86_64.tar.gz > "$TMP_DL/eva-rust-linux-x86_64.tar.gz" 2>/dev/null || true
            else
              rm -f "$TMP_DL/SHA256SUMS"
            fi
          fi
          rm -rf "$TMP_DL/git"
        fi

        # Poging 1b: HTTP release fallback (`EVA_RUST_RELEASE_BASE_URL` of GitHub Release `rust-edge-latest`)
        if [ ! -f "$TMP_DL/eva-rust-linux-x86_64.tar.gz" ] && command -v curl >/dev/null 2>&1; then
          PREBUILT_BASE="${EVA_RUST_RELEASE_BASE_URL:-https://github.com/jaapfrank/eva/releases/download/rust-edge-latest}"
          if curl -fsSL --connect-timeout 5 --max-time 25 "$PREBUILT_BASE/SHA256SUMS" -o "$TMP_DL/SHA256SUMS" 2>/dev/null \
            && grep -q "native_src_sha256=$NATIVE_SRC_SHA" "$TMP_DL/SHA256SUMS"; then
            echo "==> [Rust Edge] Voorgebouwde x86_64 release ophalen & SHA-256 verifiëren (${NATIVE_SRC_SHA:0:12})..."
            curl -fsSL --connect-timeout 5 --max-time 45 "$PREBUILT_BASE/eva-rust-linux-x86_64.tar.gz" -o "$TMP_DL/eva-rust-linux-x86_64.tar.gz" 2>/dev/null || true
          fi
        fi

        if [ -f "$TMP_DL/eva-rust-linux-x86_64.tar.gz" ] && [ -f "$TMP_DL/SHA256SUMS" ]; then
          if (cd "$TMP_DL" && grep "eva-rust-linux-x86_64.tar.gz" SHA256SUMS | sha256sum -c --status) \
            && tar -xzf "$TMP_DL/eva-rust-linux-x86_64.tar.gz" -C "$TMP_DL" \
            && (cd "$TMP_DL" && sha256sum -c --status SHA256SUMS); then
            mkdir -p /usr/local/lib/eva2
            install -m 0755 "$TMP_DL/eva-edge-rs" /usr/local/bin/eva-edge-rs
            install -m 0755 "$TMP_DL/libeva_native_rs.so" /usr/local/lib/eva2/libeva_native_rs.so
            ln -sf /usr/local/lib/eva2/libeva_native_rs.so /usr/local/lib/libeva_native_rs.so
            printf '%s\n' "$NATIVE_SRC_SHA" > /usr/local/lib/eva2/native-src.sha256
            RUST_READY=1
            echo "==> [Rust Edge] Voorgebouwde binaries geverifieerd en geïnstalleerd."
          else
            echo "==> [Rust Edge] Waarschuwing: voorgebouwde bundel faalde verificatie; schakel over naar lokale cargo-build..."
          fi
        fi
        rm -rf "$TMP_DL"
      fi

      # Poging 2: Lokale compilatie (installeert zo nodig zichtbaar build-essential + rustup, zonder stille foutonderdrukking!)
      if [ "$RUST_READY" -eq 0 ]; then
        echo "==> [Rust Edge] Lokaal compileren vanuit $EVA_REPO_DIR/native/Cargo.toml..."
        if ! command -v cc >/dev/null 2>&1; then
          echo "==> [Rust Edge] C-linker (build-essential) ontbreekt; installeren via apt-get..."
          DEBIAN_FRONTEND=noninteractive apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq build-essential pkg-config curl
        fi
        CARGO_BIN=""
        for cand_cargo in "/home/$EVA_USER/.cargo/bin/cargo" "/root/.cargo/bin/cargo" "$(command -v cargo 2>/dev/null || true)"; do
          if [ -n "$cand_cargo" ] && [ -x "$cand_cargo" ]; then
            CARGO_BIN="$cand_cargo"
            break
          fi
        done
        if [ -z "$CARGO_BIN" ]; then
          echo "==> [Rust Edge] Rust-toolchain (cargo) ontbreekt op host; rustup minimal installeren..."
          if [ "$EVA_USER" != "root" ] && [ -d "/home/$EVA_USER" ]; then
            sudo -u "$EVA_USER" sh -c 'curl --proto "=https" --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal'
            CARGO_BIN="/home/$EVA_USER/.cargo/bin/cargo"
          else
            curl --proto "=https" --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal
            CARGO_BIN="/root/.cargo/bin/cargo"
          fi
        fi
        CARGO_DIR="$(dirname "$CARGO_BIN")"
        # A previous build from another worktree may have newer mtimes
        # and identical crate versions, even with different Rust sources.
        EVA_CARGO_BUILD="$(mktemp -d /tmp/eva-cargo-target.XXXXXXXX)"
        chown "$EVA_USER" "$EVA_CARGO_BUILD"
        if [ "$EVA_USER" != "root" ]; then
          sudo -u "$EVA_USER" env PATH="$CARGO_DIR:/usr/local/bin:/usr/bin:/bin" CARGO_TARGET_DIR="$EVA_CARGO_BUILD" \
            "$CARGO_BIN" build --release --workspace --locked --manifest-path "$EVA_REPO_DIR/native/Cargo.toml"
        else
          env PATH="$CARGO_DIR:/usr/local/bin:/usr/bin:/bin" CARGO_TARGET_DIR="$EVA_CARGO_BUILD" \
            "$CARGO_BIN" build --release --workspace --locked --manifest-path "$EVA_REPO_DIR/native/Cargo.toml"
        fi
        mkdir -p /usr/local/lib/eva2
        install -m 0755 "$EVA_CARGO_BUILD/release/eva-edge-rs" /usr/local/bin/eva-edge-rs
        install -m 0755 "$EVA_CARGO_BUILD/release/libeva_native_rs.so" /usr/local/lib/eva2/libeva_native_rs.so
        if [[ "$EVA_CARGO_BUILD" == /tmp/eva-cargo-target.???????? ]]; then
          rm -rf -- "$EVA_CARGO_BUILD"
        fi
        ln -sf /usr/local/lib/eva2/libeva_native_rs.so /usr/local/lib/libeva_native_rs.so
        printf '%s\n' "$NATIVE_SRC_SHA" > /usr/local/lib/eva2/native-src.sha256
      fi
    fi

    if ! /usr/local/bin/eva-edge-rs --version >/dev/null 2>&1 || [ ! -f /usr/local/lib/eva2/libeva_native_rs.so ]; then
      echo "FOUT: /usr/local/bin/eva-edge-rs of /usr/local/lib/eva2/libeva_native_rs.so niet beschikbaar na installatie!" >&2
      exit 1
    fi

    # Zorg dat native Rust/ONNX wake-word assets (`sherpa-onnx` 3.3M int8 KWS + Silero VAD) klaarstaan (#77)
    SHERPA_DIR="/var/lib/eva2-local/wakeword/sherpa"
    if [ "$(uname -m)" = "x86_64" ] && {
      [ ! -f "$SHERPA_DIR/kws/tokens.txt" ] || [ ! -f "$SHERPA_DIR/silero_vad.onnx" ] ||
      ! (cd "$SHERPA_DIR/lib" && sha256sum --status -c - <<'SHERPA_SHA'
4b3607aebd1784b26b6f9b20e4bd974c7ab8287043e4d095cb7d2cb40b5e566e  libonnxruntime.so
a01f09f095921f3c920d4ab9034d91a8517970741eac6e818fbb8385ce921a3f  libsherpa-onnx-c-api.so
SHERPA_SHA
      ) 2>/dev/null
    }; then
      mkdir -p "$SHERPA_DIR/lib" "$SHERPA_DIR/kws"
      python3 - "$SHERPA_DIR" <<'EVA_SHERPA_FETCH_PY' || echo "==> [Rust Wake-Word] Waarschuwing: download overgeslagen (offline?); lazy retry bij start."
import hashlib, os, shutil, sys, tarfile, tempfile, urllib.request
from pathlib import Path

dest = Path(sys.argv[1])
lib_dir = dest / "lib"
kws_dir = dest / "kws"
lib_dir.mkdir(parents=True, exist_ok=True)
kws_dir.mkdir(parents=True, exist_ok=True)

def fetch(url: str, target: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "Eva-appliance-updater"})
    with urllib.request.urlopen(req, timeout=60) as resp, open(target, "wb") as out:
        shutil.copyfileobj(resp, out)

# The C ABI changes between Sherpa releases. Verify both libraries before
# publishing either, and never truncate a file a running worker may have mapped.
pins = {
    "libonnxruntime.so": "4b3607aebd1784b26b6f9b20e4bd974c7ab8287043e4d095cb7d2cb40b5e566e",
    "libsherpa-onnx-c-api.so": "a01f09f095921f3c920d4ab9034d91a8517970741eac6e818fbb8385ce921a3f",
}

def digest(path):
    if not path.is_file():
        return None
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()

with tempfile.TemporaryDirectory(prefix="eva-sherpa-") as tmp:
    tmp_p = Path(tmp)
    if any(digest(lib_dir / name) != pin for name, pin in pins.items()):
        arc = tmp_p / "sherpa-lib.tar.bz2"
        fetch("https://github.com/k2-fsa/sherpa-onnx/releases/download/v2.0.4/sherpa-onnx-v2.0.4-linux-x64-shared-no-tts-lib.tar.bz2", arc)
        if digest(arc) != "dcf27991f0c4becbc631087df6bb7459ebd9a87cbf7d92d5fbd4c77a7ba61293":
            raise ValueError("Unexpected Sherpa download")
        with tempfile.TemporaryDirectory(dir=lib_dir) as stage, tarfile.open(arc, "r:bz2") as tf:
            for m in tf:
                name = os.path.basename(m.name)
                if name in pins and m.isfile():
                    with tf.extractfile(m) as src, (Path(stage) / name).open("xb") as dst:
                        shutil.copyfileobj(src, dst)
            if any(digest(Path(stage) / name) != pin for name, pin in pins.items()):
                raise ValueError("Incomplete Sherpa runtime")
            for name in pins:
                staged = Path(stage) / name
                staged.chmod(0o755)
                staged.replace(lib_dir / name)
    if not (kws_dir / "tokens.txt").is_file():
        arc = tmp_p / "sherpa-kws.tar.bz2"
        fetch("https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01.tar.bz2", arc)
        with tarfile.open(arc, "r:bz2") as tf:
            for m in tf.getmembers():
                base = os.path.basename(m.name)
                if (base == "tokens.txt" or base.endswith(".int8.onnx")) and m.isfile():
                    with tf.extractfile(m) as src, open(kws_dir / base, "wb") as dst:
                        shutil.copyfileobj(src, dst)
    if not (dest / "silero_vad.onnx").is_file():
        fetch("https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx", dest / "silero_vad.onnx")
EVA_SHERPA_FETCH_PY
      if [ -d "$SHERPA_DIR" ] && [ "${EVA_USER:-root}" != "root" ]; then
        chown -R "$EVA_USER:$EVA_GROUP" "/var/lib/eva2-local/wakeword" 2>/dev/null || true
      fi
    fi

    # Zorg dat neurale stembiometrie (`CAM++` ONNX) en gepinde lokale gezichtsherkenning (`buffalo_l` ONNX) klaarstaan (#191)
    BUFFALO_DIR="/var/lib/eva2-local/models/buffalo_l"
    SPEAKER_ONNX="$SHERPA_DIR/speaker/speaker_embedding.onnx"
    if [ "$(uname -m)" = "x86_64" ] && [ -d "/var/lib/eva2-local" ] && { [ ! -f "$SPEAKER_ONNX" ] || [ ! -f "$BUFFALO_DIR/det_10g.onnx" ] || [ ! -f "$BUFFALO_DIR/w600k_r50.onnx" ]; }; then
      echo "==> [Biometrie ONNX] Lokale neurale stem- (CAM++) & gezichtsmodellen (SCRFD+ArcFace) verifiëren/installeren..."
      python3 - "$SPEAKER_ONNX" "$BUFFALO_DIR" <<'EVA_BIOMETRIC_FETCH_PY' || echo "==> [Biometrie ONNX] Waarschuwing: optionele modeldownload overgeslagen."
import hashlib, os, shutil, sys, tempfile, urllib.request, zipfile
from pathlib import Path

spk_target = Path(sys.argv[1])
buf_dir = Path(sys.argv[2])
SPK_SHA256 = "7acd352a0372de23ce49379b02864833b7f3f501b4ea25248fc977389f08e5fc"
PINNED = {
    "det_10g.onnx": "5838f7fe053675b1c7a08b633df49e7af5495cee0493c7dcf6697200b85b5b91",
    "w600k_r50.onnx": "4c06341c33c2ca1f86781dab0e829f88ad5b64be9fba56e56bc9ebdefc619e43",
}

def fetch(url: str, dst: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "Eva-appliance-updater"})
    with urllib.request.urlopen(req, timeout=120) as r, open(dst, "wb") as f:
        shutil.copyfileobj(r, f)

def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for ch in iter(lambda: f.read(1048576), b""):
            h.update(ch)
    return h.hexdigest()

with tempfile.TemporaryDirectory(prefix="eva-bio-") as tmp:
    tp = Path(tmp)
    if not spk_target.is_file() or sha256_file(spk_target) != SPK_SHA256:
        spk_target.parent.mkdir(parents=True, exist_ok=True)
        dl_s = tp / "speaker.onnx"
        fetch("https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/wespeaker_en_voxceleb_CAM++.onnx", dl_s)
        if sha256_file(dl_s) != SPK_SHA256:
            raise ValueError("SHA-256 mismatch for wespeaker_en_voxceleb_CAM++.onnx")
        shutil.move(str(dl_s), str(spk_target))
    if not all((buf_dir / k).is_file() and sha256_file(buf_dir / k) == v for k, v in PINNED.items()):
        buf_dir.mkdir(parents=True, exist_ok=True)
        z_path = tp / "buffalo_l.zip"
        fetch("https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_l.zip", z_path)
        with zipfile.ZipFile(z_path, "r") as zf:
            for member in zf.infolist():
                base = os.path.basename(member.filename)
                if base in PINNED:
                    cand = tp / base
                    with zf.open(member) as src, open(cand, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    if sha256_file(cand) != PINNED[base]:
                        raise ValueError(f"SHA-256 mismatch for {base}")
                    shutil.move(str(cand), str(buf_dir / base))
EVA_BIOMETRIC_FETCH_PY
      if [ "${EVA_USER:-root}" != "root" ]; then
        chown -R "$EVA_USER:$EVA_GROUP" "/var/lib/eva2-local/wakeword" "/var/lib/eva2-local/models" 2>/dev/null || true
      fi
    fi
  fi

  if [ -x /usr/local/bin/eva-edge-rs ]; then
    RUST_UNIT_RELOAD=0
    if [ -f /etc/systemd/system/eva2-local-owner.service ] && ! grep -q "/usr/local/bin/eva-edge-rs owner-proxy" /etc/systemd/system/eva2-local-owner.service 2>/dev/null; then
      cat > /etc/systemd/system/eva2-local-owner.service << EOFO
[Unit]
Description=Eva2 local owner dashboard proxy (Rust eva-edge-rs)
After=network.target eva2-local-core.service

[Service]
User=$EVA_USER
Group=$EVA_GROUP
ExecStart=/usr/local/bin/eva-edge-rs owner-proxy
LoadCredential=dashboard-token:/var/lib/eva2-local/secrets/dashboard-token
Restart=on-failure
RestartSec=2
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOFO
      RUST_UNIT_RELOAD=1
    fi

    if [ -f /etc/systemd/system/eva2-local-model-lease.service ] && ! grep -q "/usr/local/bin/eva-edge-rs lease-publisher" /etc/systemd/system/eva2-local-model-lease.service 2>/dev/null; then
      AUTH_SRC="$(sed -n 's/.*--source[= ]\([^ ]*\).*/\1/p' /etc/systemd/system/eva2-local-model-lease.service | head -n1 | tr -d '\r')"
      [ -z "$AUTH_SRC" ] && AUTH_SRC="/home/$EVA_USER/.codex/auth.json"
      SUPP_GROUPS="eva-runtime"
      if getent group docker >/dev/null 2>&1; then
        SUPP_GROUPS="eva-runtime docker"
      fi
      cat > /etc/systemd/system/eva2-local-model-lease.service << EOFL
[Unit]
Description=Eva2 unified model & Hindsight credential lease publisher (Rust eva-edge-rs)
After=network.target docker.service

[Service]
User=$EVA_USER
Group=$EVA_GROUP
SupplementaryGroups=$SUPP_GROUPS
WorkingDirectory=$EVA_REPO_DIR
ExecStart=/usr/local/bin/eva-edge-rs lease-publisher --source $AUTH_SRC --model-target /var/lib/eva2-local/model-lease/auth.json --hindsight-target /var/lib/eva2-local/hindsight-access/auth.json --hindsight-port 44672 --hindsight-container eva2-local-hindsight
Restart=always
RestartSec=2
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
EOFL
      RUST_UNIT_RELOAD=1
    fi

    # Schakel en verwijder de vervallen Python lease-/starter-units definitief uit zodat geen script ze herstart (#68)
    for legacy_lease in eva2-local-hindsight-lease.service eva2-local-hindsight-starter.service; do
      if systemctl is-active --quiet "$legacy_lease" 2>/dev/null || systemctl is-enabled --quiet "$legacy_lease" 2>/dev/null || [ -f "/etc/systemd/system/$legacy_lease" ]; then
        systemctl stop "$legacy_lease" 2>/dev/null || true
        systemctl disable "$legacy_lease" 2>/dev/null || true
        rm -f "/etc/systemd/system/$legacy_lease"
        RUST_UNIT_RELOAD=1
      fi
    done

    if [ "$RUST_UNIT_RELOAD" -eq 1 ]; then
      systemctl daemon-reload 2>/dev/null || true
    fi
  fi

  # Synchroniseer verzegelde MCP-catalogus & onderzoeksbeleid VOOR herstart van Core (voorkomt mcp_gateway.py:560 mismatch!)
  if [ -n "$EVA_PY" ] && [ -d "/var/lib/eva2-local" ]; then
    if [ -d "/var/lib/eva2-local/private" ]; then
      chown -R "$EVA_USER:$EVA_GROUP" /var/lib/eva2-local/private 2>/dev/null || true
      chmod 0700 /var/lib/eva2-local/private 2>/dev/null || true
      chmod 0600 /var/lib/eva2-local/private/*.json 2>/dev/null || true
    fi
    if [ -f "/var/lib/eva2-local/runtime.env" ]; then
      chown "$EVA_USER:$EVA_GROUP" /var/lib/eva2-local/runtime.env 2>/dev/null || true
      chmod 0600 /var/lib/eva2-local/runtime.env 2>/dev/null || true
    fi
    sudo -u "$EVA_USER" PYTHONPATH="$EVA_REPO_DIR/src" "$EVA_PY" -c '
from pathlib import Path
from eva.contracts.canonical_json import canonical_json_bytes, canonical_sha256
from eva.operations.appliance_mcp_gateway import build_appliance_gateway_catalog
from eva.operations.installer_identity_storage import atomic_write_private
import json, os
rt = Path("/var/lib/eva2-local")
priv = rt / "private"
if priv.is_dir():
    os.chmod(priv, 0o700)
    cat_p = priv / "mcp-gateway-catalog.json"
    if cat_p.is_file():
        os.chmod(cat_p, 0o600)
    atomic_write_private(cat_p, canonical_json_bytes(build_appliance_gateway_catalog()))
    vp_p, rp_p = priv / "household-voice-policy.json", priv / "household-research-policy.json"
    if vp_p.is_file() and rp_p.is_file():
        os.chmod(rp_p, 0o600)
        vp = json.loads(vp_p.read_text(encoding="utf-8"))
        rp = json.loads(rp_p.read_text(encoding="utf-8"))
        if isinstance(vp, dict) and isinstance(rp, dict):
            rp["state"] = "enabled" if vp.get("state") == "enabled" else "revoked"
            rp["household_policy_id"] = str(vp["policy_id"])
            rp["household_policy_sha256"] = canonical_sha256(vp)
            rp["devices"] = dict(vp["devices"])
            rp["effective_at"] = str(vp["effective_at"])
            rp["expires_at"] = str(vp["expires_at"])
            atomic_write_private(rp_p, (json.dumps(rp, indent=2, sort_keys=True) + "\n").encode("utf-8"))
env_p = rt / "runtime.env"
if env_p.is_file():
    kv = {}
    for ln in env_p.read_text(encoding="utf-8").splitlines():
        if "=" in ln and not ln.lstrip().startswith("#"):
            k, v = ln.split("=", 1)
            kv[k.strip()] = v.strip()
    if kv:
        mdl = kv.get("EVA_CONVERSATION_MODEL", "gpt-6.2-astra")
        if mdl == "gpt-6.3-astra":
            kv["EVA_CONVERSATION_CONTACT_MODEL"] = mdl
            kv["EVA_CONVERSATION_CONTACT_REASONING_EFFORT"] = "low"
            if kv.get("EVA_CONVERSATION_REASONING_EFFORT") not in ("high", "xhigh", "max"):
                kv["EVA_CONVERSATION_REASONING_EFFORT"] = "high"
        elif mdl == "gpt-6.2-astra":
            kv["EVA_CONVERSATION_CONTACT_MODEL"] = "gpt-6.2-sol"
            kv["EVA_CONVERSATION_CONTACT_REASONING_EFFORT"] = "low"
            if kv.get("EVA_CONVERSATION_REASONING_EFFORT") not in ("medium", "high"):
                kv["EVA_CONVERSATION_REASONING_EFFORT"] = "medium"
        elif mdl == "gpt-6-astra":
            kv["EVA_CONVERSATION_CONTACT_MODEL"] = "gpt-6-sol"
            kv["EVA_CONVERSATION_CONTACT_REASONING_EFFORT"] = "none"
            if kv.get("EVA_CONVERSATION_REASONING_EFFORT") not in ("medium", "high"):
                kv["EVA_CONVERSATION_REASONING_EFFORT"] = "medium"
        else:
            kv["EVA_CONVERSATION_REASONING_EFFORT"] = "low"
            kv["EVA_CONVERSATION_CONTACT_MODEL"] = mdl
            kv["EVA_CONVERSATION_CONTACT_REASONING_EFFORT"] = "low"
        if "EVA_DELEGATED_WORK_POLL_SECONDS" in kv:
            kv["EVA_DELEGATED_WORK_POLL_SECONDS"] = "0.5"
        kv.setdefault("EVA_WILL_MIN_INTERVAL_SECONDS", "2700")
        tg_tok_f = kv.get("EVA_TELEGRAM_BOT_TOKEN_FILE", "").strip()
        tg_bind_f = kv.get("EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE", "").strip()
        has_tg_route = (
            kv.get("EVA_DELEGATED_WORK_ENABLED", "").lower() == "true"
            and bool(tg_tok_f and Path(tg_tok_f).is_file() and Path(tg_tok_f).stat().st_size > 0)
            and bool(tg_bind_f and Path(tg_bind_f).is_file())
        )
        kv["EVA_DELEGATED_RESULT_DELIVERY_ENABLED"] = "true" if has_tg_route else "false"
        if has_tg_route and kv.get("EVA_TELEGRAM_CONTACTS_ENABLED", "").strip().lower() != "false":
            kv["EVA_TELEGRAM_CONTACTS_ENABLED"] = "true"
        os.chmod(env_p, 0o600)
        atomic_write_private(env_p, ("\n".join(f"{k}={kv[k]}" for k in sorted(kv)) + "\n").encode("utf-8"))
try:
    from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub
    hub = UniversalIntegrationHub(rt)
    hub.list_services()
    hub.aide2.diagnose_and_self_heal(auto_repair=False)
except Exception:
    pass
' 2>/dev/null || true
  fi

  # Schakel en verwijder de samengevoegde gateway- en telegram-units definitief uit (#78: draaien nu in eva2-local-core.service!)
  CONSOL_RELOAD=0
  for retired_svc in eva2-local-gateway.service eva2-local-telegram.service; do
    if systemctl is-active --quiet "$retired_svc" 2>/dev/null || systemctl is-enabled --quiet "$retired_svc" 2>/dev/null || [ -f "/etc/systemd/system/$retired_svc" ]; then
      systemctl stop "$retired_svc" 2>/dev/null || true
      systemctl disable "$retired_svc" 2>/dev/null || true
      rm -f "/etc/systemd/system/$retired_svc"
      rm -rf "/etc/systemd/system/$retired_svc.d"
      CONSOL_RELOAD=1
    fi
  done
  for dep_unit in /etc/systemd/system/eva2-local-core.service /etc/systemd/system/eva2-local-worker.service; do
    if [ -f "$dep_unit" ] && grep -q "eva2-local-gateway.service" "$dep_unit" 2>/dev/null; then
      sed -i -e 's/ eva2-local-gateway\.service//g' -e '/^Wants=eva2-local-gateway\.service$/d' "$dep_unit"
      CONSOL_RELOAD=1
    fi
  done
  if [ "$CONSOL_RELOAD" -eq 1 ]; then
    systemctl daemon-reload 2>/dev/null || true
  fi

  systemctl reset-failed eva2-local-core.service eva2-local-worker.service eva2-local-owner.service eva2-local-model-lease.service 2>/dev/null || true
  if [ -f /etc/systemd/system/eva2-local-model-lease.service ]; then
    systemctl enable eva2-local-model-lease.service 2>/dev/null || true
    systemctl restart eva2-local-model-lease.service 2>/dev/null || true
  fi
  if [ -f /etc/systemd/system/eva2-local-hindsight-lease.service ]; then
    systemctl restart eva2-local-hindsight-lease.service 2>/dev/null || true
  fi
  required_restart eva2-local-core.service
  if grep -qx 'EVA_DELEGATED_WORK_ENABLED=true' /var/lib/eva2-local/runtime.env; then
    # Wacht tot 20s als een zelfstandige achtergrondtaak (`call_started`) actief loopt, zodat die niet halverwege afgebroken wordt
    if command -v docker >/dev/null 2>&1 && docker ps --format '{{.Names}}' 2>/dev/null | grep -qx 'eva2-local-postgres'; then
      for _w in 1 2 3 4 5 6 7 8 9 10; do
        ACTIVE_RUNS=$(docker exec eva2-local-postgres psql -U postgres -d eva2 -t -A -c "SELECT count(*) FROM eva_core.delegated_work_runs WHERE state = 'call_started';" 2>/dev/null || echo "0")
        if [ "${ACTIVE_RUNS:-0}" = "0" ]; then break; fi
        echo "==> Wacht kort op ${ACTIVE_RUNS} lopende achtergrondtaak vóór worker-herstart..."
        sleep 2
      done
    fi
    required_restart eva2-local-worker.service
    worker_port=$(sed -n 's/^EVA_DELEGATED_WORK_HEALTH_PORT=//p' /var/lib/eva2-local/runtime.env)
    worker_port=${worker_port:-44718}
    [[ "$worker_port" =~ ^[0-9]{1,5}$ ]] || update_abort "ongeldige workerpoort."
    worker_ready=0
    for _ in {1..45}; do
      pid=$(systemctl show -p MainPID --value eva2-local-worker.service)
      if [[ "/proc/$pid/exe" -ef "$EVA_VENV/bin/eva-worker-rs" ]] &&
          curl --noproxy '*' -fs --max-time 2 "http://127.0.0.1:$worker_port/health" |
          grep -q '"state":"ready"'; then
        worker_ready=1
        break
      fi
      sleep 1
    done
    [ "$worker_ready" = 1 ] || update_abort "de geïnstalleerde Rust-worker is niet gereed."
  fi
  if [ -f /etc/systemd/system/eva2-local-owner.service ]; then
    systemctl enable eva2-local-owner.service 2>/dev/null || true
    systemctl restart eva2-local-owner.service 2>/dev/null || true
  fi
  if [ "$SKIP_WIZARD_RESTART" -eq 0 ]; then
    required_restart eva2-appliance-wizard.service
  fi
fi

# EVA_READY_STAMP_BEGIN
write_appliance_ready_stamp() {
  local directory="$1" sha="$2" artifact="$3"
  [ -d "$directory" ] || return 0
  [ "${#sha}" -eq 40 ] && [[ "$sha" != *[!0-9a-f]* ]] || return 1
  case "$artifact" in
    last-synced-commit.txt|last-runtime-verified-commit.txt) ;;
    *) return 1 ;;
  esac
  local -a writer=(bash -c '
    set -e
    directory="$1"
    sha="$2"
    artifact="$3"
    tmp="$(mktemp "$directory/.last-ready.XXXXXXXX")"
    cleanup() { rm -f -- "$tmp"; }
    trap cleanup EXIT
    printf "%s\n" "$sha" > "$tmp"
    mv -fT -- "$tmp" "$directory/$artifact"
  ' eva-ready "$directory" "$sha" "$artifact")
  if [ "$(id -u)" -eq 0 ] && [ "${EVA_USER:-root}" != root ]; then
    runuser -u "$EVA_USER" -- "${writer[@]}"
  else
    "${writer[@]}"
  fi
}
# EVA_READY_STAMP_END

# EVA_RUNTIME_GATE_BEGIN
verify_and_record_appliance_runtime() {
  local directory="$1" expected="$2" previous="$3" wizard_deferred="$4"
  local healthy=0 wait_attempt
  for wait_attempt in $(seq 1 20); do
    if updated_entrypoints_ready "$expected" "$wizard_deferred"; then
      healthy=1
      break
    fi
    sleep 1
  done
  if [ "$healthy" -ne 1 ]; then
    printf 'Eva versie %.12s staat op schijf, maar de vereiste draaiende versie kon niet worden bevestigd. Vorige bronversie: %.12s. Geen automatische terugval uitgevoerd.\n' "$expected" "$previous" >&2
    return 1
  fi
  write_appliance_ready_stamp "$directory" "$expected" last-synced-commit.txt ||
    { echo "Eva reageert, maar de gesynchroniseerde versie kon niet worden opgeslagen." >&2; return 1; }
  if [ "$wizard_deferred" -eq 0 ]; then
    # The older last-known-healthy marker was reachability-only, not version evidence.
    write_appliance_ready_stamp "$directory" "$expected" last-runtime-verified-commit.txt ||
      { echo "Eva reageert, maar de laatst gezonde versie kon niet worden opgeslagen." >&2; return 1; }
    printf 'Eva op versie %.12s (was %.12s): Core en Wizard draaien deze versie.\n' "$expected" "$previous"
  else
    printf 'Eva-bron %.12s gesynchroniseerd: Core draait deze versie en de bestaande koppelpagina reageert; nieuwe Wizard nog niet geverifieerd.\n' "$expected"
  fi
}
# EVA_RUNTIME_GATE_END

verify_and_record_appliance_runtime /var/lib/eva2-local/work/model-providers \
  "$AFTER_SHA" "$BEFORE_SHA" "$SKIP_WIZARD_RESTART" || exit 1

if [ -n "$previous_venv" ]; then runtime_stage finish "$previous_venv"; fi

# Extra diagnostics are informative, not a substitute for the readiness gate.
if [ -n "${EVA_PY:-}" ] && [ -f "$EVA_REPO_DIR/src/tools/check_live_eva_reality.py" ]; then
  "$EVA_PY" "$EVA_REPO_DIR/src/tools/check_live_eva_reality.py" \
    --repo-root "$EVA_REPO_DIR" \
    --runtime-root /var/lib/eva2-local \
    --warn-only
  if [ -f /var/lib/eva2-local/work/model-providers/live-reality-check.json ]; then
    chown "$EVA_USER:$EVA_GROUP" /var/lib/eva2-local/work/model-providers/live-reality-check.json 2>/dev/null || true
    chmod 0600 /var/lib/eva2-local/work/model-providers/live-reality-check.json 2>/dev/null || true
  fi
fi

#!/usr/bin/env bash
# Eva 1-Klik Updater voor Ubuntu Appliance (/opt/eva2) en WSL2
set -euo pipefail

SKIP_WIZARD_RESTART=0
CUSTOM_REPO=""
for arg in "$@"; do
  if [ "$arg" = "--skip-wizard-restart" ]; then
    SKIP_WIZARD_RESTART=1
  elif [ -z "$CUSTOM_REPO" ]; then
    CUSTOM_REPO="$arg"
  fi
done

REPO_URL="${EVA_REPO_URL:-https://github.com/jaapfrank/eva.git}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_REPO="$(cd "$SCRIPT_DIR/../.." 2>/dev/null && pwd || echo /opt/eva2)"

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

echo "==> Eva bijwerken in $EVA_REPO_DIR..."

git config --global --add safe.directory "$EVA_REPO_DIR" 2>/dev/null || true

# Herstel oudere /opt/eva2-installaties zonder .git (van eerdere git-archive installaties) automatisch naar een echte git-repo
if [ ! -d "$EVA_REPO_DIR/.git" ]; then
  echo "==> $EVA_REPO_DIR miste .git; git-koppeling automatisch herstellen..."
  git -C "$EVA_REPO_DIR" init -q
  git -C "$EVA_REPO_DIR" config core.autocrlf false
  git -C "$EVA_REPO_DIR" remote add origin "$REPO_URL" 2>/dev/null || git -C "$EVA_REPO_DIR" remote set-url origin "$REPO_URL"
fi

# Op /opt/eva2 (appliance-kopie): altijd schoon gelijkzetten aan origin/main zodat CRLF/rechten nooit blokkeren.
# Op /mnt/* (Windows-hostmap): Update-Eva.cmd heeft git al razendsnel onder Windows bijgewerkt; sla trage 9P git-fetch over!
case "$EVA_REPO_DIR" in
  /mnt/*)
    BEFORE_SHA="$(head -c 8 "$EVA_REPO_DIR/.git/refs/heads/main" 2>/dev/null || echo 'win-dev')"
    AFTER_SHA="$BEFORE_SHA"
    ;;
  *)
    BEFORE_SHA="$(git -C "$EVA_REPO_DIR" rev-parse --short HEAD 2>/dev/null || echo 'onbekend')"
    git -C "$EVA_REPO_DIR" fetch origin main --quiet
    git -C "$EVA_REPO_DIR" config core.autocrlf false
    git -C "$EVA_REPO_DIR" checkout -f -B main origin/main --quiet
    git -C "$EVA_REPO_DIR" reset --hard origin/main --quiet
    find "$EVA_REPO_DIR" -type f \( -name '*.py' -o -name '*.sh' -o -name '*.mjs' -o -name '*.js' -o -name '*.cjs' -o -name '*.html' -o -name '*.css' -o -name '*.json' -o -name '*.sql' -o -name '*.txt' -o -name '*.md' \) -exec sed -i 's/\r$//' {} + 2>/dev/null || true
    if [ "$(id -u)" -eq 0 ] && [ "$EVA_USER" != "root" ]; then
      chown -R "$EVA_USER:$EVA_GROUP" "$EVA_REPO_DIR" 2>/dev/null || true
    fi
    AFTER_SHA="$(git -C "$EVA_REPO_DIR" rev-parse --short HEAD)"
    ;;
esac

# Installeer/ververs /usr/local/bin/update-eva en sudoers wanneer we als root draaien
if [ "$(id -u)" -eq 0 ]; then
  if [ -f "$EVA_REPO_DIR/deploy/appliance/update-eva.sh" ]; then
    install -m 0755 "$EVA_REPO_DIR/deploy/appliance/update-eva.sh" /usr/local/bin/update-eva
  fi
  if [ "$EVA_USER" != "root" ] && [ -d /etc/sudoers.d ]; then
    cat > /etc/sudoers.d/eva2-appliance << EOF
$EVA_USER ALL=(root) NOPASSWD: ALL
EOF
    chmod 0440 /etc/sudoers.d/eva2-appliance
  fi

  # Synchroniseer Python .pth koppeling (verwijder eventuele oude statische site-packages/eva kopie + .pyc cache!)
  EVA_PY="/home/$EVA_USER/.venvs/eva/bin/python"
  if [ ! -x "$EVA_PY" ] && [ -x "/opt/eva2/.venv/bin/python" ]; then
    EVA_PY="/opt/eva2/.venv/bin/python"
  elif [ ! -x "$EVA_PY" ]; then
    EVA_PY="$(command -v python3 || true)"
  fi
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

  # Zorg dat eva2-local-worker.service aanwezig is op oudere installaties
  if [ ! -f /etc/systemd/system/eva2-local-worker.service ] && [ -x "$EVA_PY" ] && [ -d /var/lib/eva2-local ]; then
    cat > /etc/systemd/system/eva2-local-worker.service << EOFW
[Unit]
Description=Eva2 local Delegated Research & Digital Worker
After=network.target docker.service eva2-local-gateway.service eva2-local-core.service
Wants=eva2-local-gateway.service

[Service]
User=$EVA_USER
Group=eva-runtime
WorkingDirectory=$EVA_REPO_DIR
EnvironmentFile=/var/lib/eva2-local/runtime.env
ExecStart=$EVA_PY -m eva.bootstrap.delegated_work_service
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

  # Bouw en activeer de native Rust edge-daemon (`eva-edge-rs`) & DSP-bibliotheek (`libeva_native_rs.so`) (#14)
  CARGO_BIN=""
  for cand_cargo in "/home/$EVA_USER/.cargo/bin/cargo" "/root/.cargo/bin/cargo" "$(command -v cargo 2>/dev/null || true)"; do
    if [ -n "$cand_cargo" ] && [ -x "$cand_cargo" ]; then
      CARGO_BIN="$cand_cargo"
      break
    fi
  done
  if [ -n "$CARGO_BIN" ] && [ -f "$EVA_REPO_DIR/native/Cargo.toml" ]; then
    CARGO_DIR="$(dirname "$CARGO_BIN")"
    mkdir -p /tmp/eva-cargo-target && chmod 1777 /tmp/eva-cargo-target 2>/dev/null || true
    if [ "$EVA_USER" != "root" ]; then
      sudo -u "$EVA_USER" env PATH="$CARGO_DIR:/usr/local/bin:/usr/bin:/bin" CARGO_TARGET_DIR=/tmp/eva-cargo-target \
        "$CARGO_BIN" build --release --workspace --manifest-path "$EVA_REPO_DIR/native/Cargo.toml" >/dev/null 2>&1 || true
    else
      env PATH="$CARGO_DIR:/usr/local/bin:/usr/bin:/bin" CARGO_TARGET_DIR=/tmp/eva-cargo-target \
        "$CARGO_BIN" build --release --workspace --manifest-path "$EVA_REPO_DIR/native/Cargo.toml" >/dev/null 2>&1 || true
    fi
    if [ -f /tmp/eva-cargo-target/release/eva-edge-rs ]; then
      install -m 0755 /tmp/eva-cargo-target/release/eva-edge-rs /usr/local/bin/eva-edge-rs
    fi
    if [ -f /tmp/eva-cargo-target/release/libeva_native_rs.so ]; then
      mkdir -p /usr/local/lib/eva2
      install -m 0755 /tmp/eva-cargo-target/release/libeva_native_rs.so /usr/local/lib/eva2/libeva_native_rs.so
    fi
  fi

  if [ -x /usr/local/bin/eva-edge-rs ]; then
    RUST_UNIT_RELOAD=0
    if [ -f /etc/systemd/system/eva2-local-owner.service ] && grep -q "local-owner\.mjs" /etc/systemd/system/eva2-local-owner.service 2>/dev/null; then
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

    if [ -f /etc/systemd/system/eva2-local-model-lease.service ] && grep -q "eva\.operations\.model_credentials" /etc/systemd/system/eva2-local-model-lease.service 2>/dev/null; then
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
      for legacy_lease in eva2-local-hindsight-lease.service eva2-local-hindsight-starter.service; do
        if systemctl is-active --quiet "$legacy_lease" 2>/dev/null || systemctl is-enabled --quiet "$legacy_lease" 2>/dev/null; then
          systemctl stop "$legacy_lease" 2>/dev/null || true
          systemctl disable "$legacy_lease" 2>/dev/null || true
        fi
      done
    fi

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
    sudo -u "$EVA_USER" AFTER_SHA_ENV="$AFTER_SHA" PYTHONPATH="$EVA_REPO_DIR/src" "$EVA_PY" -c '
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
        if mdl == "gpt-6.2-astra":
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
        kv["EVA_DELEGATED_RESULT_DELIVERY_ENABLED"] = "true"
        os.chmod(env_p, 0o600)
        atomic_write_private(env_p, ("\n".join(f"{k}={kv[k]}" for k in sorted(kv)) + "\n").encode("utf-8"))
try:
    from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub
    hub = UniversalIntegrationHub(rt)
    hub.list_services()
    hub.aide2.diagnose_and_self_heal(auto_repair=False)
except Exception:
    pass
mp_dir = rt / "work" / "model-providers"
if mp_dir.is_dir() and os.environ.get("AFTER_SHA_ENV"):
    (mp_dir / "last-synced-commit.txt").write_text(os.environ["AFTER_SHA_ENV"].strip() + "\n", encoding="utf-8")
' 2>/dev/null || true
  fi

  systemctl reset-failed eva2-local-gateway.service eva2-local-core.service eva2-local-worker.service eva2-local-owner.service eva2-local-telegram.service 2>/dev/null || true
  for lease_svc in eva2-local-model-lease.service eva2-local-hindsight-lease.service; do
    if systemctl is-active --quiet "$lease_svc" 2>/dev/null; then
      systemctl restart "$lease_svc" 2>/dev/null || true
    fi
  done
  systemctl restart eva2-local-gateway.service 2>/dev/null || true
  sleep 1
  if systemctl is-enabled --quiet eva2-local-core.service 2>/dev/null || systemctl is-active --quiet eva2-local-core.service 2>/dev/null || [ -f /etc/systemd/system/eva2-local-core.service ]; then
    systemctl restart eva2-local-core.service 2>/dev/null || true
  fi
  if systemctl is-enabled --quiet eva2-local-worker.service 2>/dev/null || systemctl is-active --quiet eva2-local-worker.service 2>/dev/null || [ -f /etc/systemd/system/eva2-local-worker.service ]; then
    systemctl restart eva2-local-worker.service 2>/dev/null || true
  fi
  if systemctl is-active --quiet eva2-local-owner.service 2>/dev/null; then
    systemctl restart eva2-local-owner.service 2>/dev/null || true
  fi
  if systemctl is-enabled --quiet eva2-local-telegram.service 2>/dev/null || systemctl is-active --quiet eva2-local-telegram.service 2>/dev/null; then
    systemctl restart eva2-local-telegram.service 2>/dev/null || true
  fi
  if [ "$SKIP_WIZARD_RESTART" -eq 0 ]; then
    systemctl restart eva2-appliance-wizard.service 2>/dev/null || true
  fi
fi

echo "==> Klaar! Eva staat op versie $AFTER_SHA (was $BEFORE_SHA)."

# Live-realiteitscheck (#71): altijd luid rapporteren, nooit stilzwijgend inslikken
if [ -n "${EVA_PY:-}" ] && [ -f "$EVA_REPO_DIR/src/tools/check_live_eva_reality.py" ]; then
  sleep 2
  "$EVA_PY" "$EVA_REPO_DIR/src/tools/check_live_eva_reality.py" \
    --repo-root "$EVA_REPO_DIR" \
    --runtime-root /var/lib/eva2-local \
    --warn-only
  if [ -f /var/lib/eva2-local/work/model-providers/live-reality-check.json ]; then
    chown "$EVA_USER:$EVA_GROUP" /var/lib/eva2-local/work/model-providers/live-reality-check.json 2>/dev/null || true
    chmod 0600 /var/lib/eva2-local/work/model-providers/live-reality-check.json 2>/dev/null || true
  fi
fi

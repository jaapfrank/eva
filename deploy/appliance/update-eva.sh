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

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_REPO="$(cd "$SCRIPT_DIR/../.." 2>/dev/null && pwd || echo /opt/eva2)"

if [ -n "$CUSTOM_REPO" ] && [ -d "$CUSTOM_REPO/.git" ]; then
  EVA_REPO_DIR="$CUSTOM_REPO"
elif [ -d "/opt/eva2/.git" ]; then
  EVA_REPO_DIR="/opt/eva2"
else
  EVA_REPO_DIR="$DEFAULT_REPO"
fi

echo "==> Eva bijwerken in $EVA_REPO_DIR..."

# Bepaal de actieve Eva-systeemgebruiker uit eva2-appliance-wizard.service
EVA_USER="root"
if [ -f /etc/systemd/system/eva2-appliance-wizard.service ]; then
  SVC_USER="$(grep -E '^User=' /etc/systemd/system/eva2-appliance-wizard.service | head -n1 | cut -d= -f2 | tr -d ' \r' || true)"
  if [ -n "$SVC_USER" ]; then
    EVA_USER="$SVC_USER"
  fi
fi
EVA_GROUP="$(id -gn "$EVA_USER" 2>/dev/null || echo "$EVA_USER")"

git config --global --add safe.directory "$EVA_REPO_DIR" 2>/dev/null || true
git -C "$EVA_REPO_DIR" fetch origin main --quiet
BEFORE_SHA="$(git -C "$EVA_REPO_DIR" rev-parse --short HEAD)"
git -C "$EVA_REPO_DIR" merge --ff-only origin/main
AFTER_SHA="$(git -C "$EVA_REPO_DIR" rev-parse --short HEAD)"

# Op native Linux (/opt/eva2): normaliseer eventuele CRLF en herstel eigenaarschap zodat de wizard zelf git-status kan lezen
case "$EVA_REPO_DIR" in
  /mnt/*) ;;
  *)
    find "$EVA_REPO_DIR" -type f \( -name '*.py' -o -name '*.sh' -o -name '*.mjs' -o -name '*.js' -o -name '*.cjs' -o -name '*.html' -o -name '*.css' -o -name '*.json' -o -name '*.sql' -o -name '*.txt' -o -name '*.md' \) -exec sed -i 's/\r$//' {} + 2>/dev/null || true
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
$EVA_USER ALL=(root) NOPASSWD: /usr/local/bin/update-eva, /usr/local/bin/update-eva --skip-wizard-restart, /usr/bin/systemctl restart eva2-appliance-wizard.service, /usr/bin/systemctl enable eva2-local-core.service eva2-local-owner.service, /usr/bin/systemctl enable eva2-local-gateway.service, /usr/bin/systemctl restart eva2-local-gateway.service, /usr/bin/systemctl start eva2-local-gateway.service, /usr/bin/systemctl stop eva2-local-gateway.service, /usr/bin/systemctl enable eva2-local-worker.service, /usr/bin/systemctl restart eva2-local-worker.service, /usr/bin/systemctl start eva2-local-worker.service, /usr/bin/systemctl stop eva2-local-worker.service, /usr/bin/systemctl restart eva2-local-core.service, /usr/bin/systemctl start eva2-local-core.service, /usr/bin/systemctl stop eva2-local-core.service, /usr/bin/systemctl restart eva2-local-owner.service, /usr/bin/systemctl start eva2-local-owner.service, /usr/bin/systemctl stop eva2-local-owner.service, /usr/bin/systemctl restart eva2-local-core.service eva2-local-owner.service, /usr/bin/systemctl enable eva2-local-telegram.service, /usr/bin/systemctl restart eva2-local-telegram.service, /usr/bin/systemctl start eva2-local-telegram.service, /usr/bin/systemctl stop eva2-local-telegram.service
EOF
    chmod 0440 /etc/sudoers.d/eva2-appliance
  fi

  systemctl restart eva2-local-gateway.service 2>/dev/null || true
  if systemctl is-enabled --quiet eva2-local-core.service 2>/dev/null || systemctl is-active --quiet eva2-local-core.service 2>/dev/null; then
    systemctl restart eva2-local-core.service 2>/dev/null || true
  fi
  if systemctl is-active --quiet eva2-local-worker.service 2>/dev/null; then
    systemctl restart eva2-local-worker.service 2>/dev/null || true
  fi
  if systemctl is-active --quiet eva2-local-owner.service 2>/dev/null; then
    systemctl restart eva2-local-owner.service 2>/dev/null || true
  fi
  if [ "$SKIP_WIZARD_RESTART" -eq 0 ]; then
    systemctl restart eva2-appliance-wizard.service 2>/dev/null || true
  fi
fi

echo "==> Klaar! Eva staat op versie $AFTER_SHA (was $BEFORE_SHA)."

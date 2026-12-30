#!/usr/bin/env bash
# First installation only. Supply the immutable ID of the locally tested image.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
image="${1:-}"
[[ $EUID == 0 && $image =~ ^sha256:[0-9a-f]{64}$ ]]
[[ $(docker image inspect --format '{{.Id}}' "$image") == "$image" ]]
getent group eva-runtime >/dev/null
getent group docker >/dev/null
config=/etc/eva2/programming
code=/opt/eva-programming
unit=/etc/systemd/system/eva-programming.service
for target in "$config" "$code" "$unit"; do
    if [[ -e "$target" || -L "$target" ]]; then
        echo "Existing deployment path, refusing to replace $target" >&2
        exit 1
    fi
done
install -d -m 0755 "$code" "$code/eva" "$code/eva/operations"
install -m 0644 ../../src/eva/private_files.py "$code/eva/"
install -m 0644 ../../src/eva/operations/{programming_service,programming_transport,programming_workspace,private_file_owner}.py "$code/eva/operations/"
(cd "$code" && /usr/bin/python3 -EsB -c 'import eva.operations.programming_service')
install -d -m 0750 -g eva-runtime "$config"
printf '%s\n' "$image" > "$config/image"
/usr/bin/python3 -I -c 'import secrets; print(secrets.token_hex(32))' > "$config/token"
printf '%s\n' '{"url":"http://127.0.0.1:8796","token_file":"/etc/eva2/programming/token","timeout_seconds":120}' > "$config/client.json"
chgrp eva-runtime "$config/token" "$config/client.json"
chmod 0640 "$config/token" "$config/client.json"
install -m 0644 eva-programming.service "$unit"
systemctl daemon-reload
systemctl enable --now eva-programming.service
echo 'Client setting for core and worker: EVA_PROGRAMMING_WORKSPACE_CLIENT_FILE=/etc/eva2/programming/client.json'

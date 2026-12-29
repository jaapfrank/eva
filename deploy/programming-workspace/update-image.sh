#!/usr/bin/env bash
# Run only during a maintenance window with task admission paused and all work drained.
set -euo pipefail
umask 077
dir=/etc/eva2/programming
file=$dir/image
unit=eva-programming.service
source_dir=$(cd "$(dirname "$0")/../../src/eva/operations" && pwd)
host=/opt/eva-programming/eva/operations
launcher=programming_workspace.py
[[ $EUID == 0 && $# == 1 && $1 =~ ^sha256:[0-9a-f]{64}$ ]]
[[ $(realpath -e "$dir") == "$dir" && -d $dir ]]
exec 9<"$dir"
flock -n 9
[[ -f $file && ! -L $file && $(stat -c %u "$file") == 0 ]]
old=$(cat "$file")
[[ $old =~ ^sha256:[0-9a-f]{64}$ ]]
for id in "$old" "$1"; do
    [[ $(docker image inspect --format '{{.Id}}' "$id") == "$id" ]]
done
systemctl is-active --quiet "$unit"
[[ $(realpath -e "$host") == "$host" && -f $host/$launcher && ! -L $host/$launcher ]]
for name in programming_service.py programming_transport.py; do
    cmp "$source_dir/$name" "$host/$name" || { echo "Different host version, update the service first" >&2; exit 1; }
done
if [[ $old == "$1" ]] && cmp -s "$source_dir/$launcher" "$host/$launcher"; then exit 0; fi

idle() {
    local containers
    containers=$(docker ps -aq --filter label=eva.programming) || return 1
    [[ -z $containers ]] || { echo "Programming containers still exist" >&2; return 1; }
    containers=$(docker ps -aq --filter 'name=^/eva-programming-') || return 1
    [[ -z $containers ]] || { echo "Programming containers still exist" >&2; return 1; }
}
start_ready() {
    systemctl start "$unit" || return 1
    for _ in {1..30}; do
        sleep 1
        if systemctl is-active --quiet "$unit" && (exec 3<>/dev/tcp/127.0.0.1/8796) 2>/dev/null; then
            return 0
        fi
    done
    return 1
}
idle
backup=$(mktemp "$dir/image.previous.XXXXXXXX")
cp -p -- "$file" "$backup"
cp -p -- "$host/$launcher" "$backup.launcher"
echo "Previous image ID and launcher saved in $backup and $backup.launcher"
replace_launcher() {
    local staged
    staged=$(mktemp "$host/.launcher.XXXXXXXX") || return 1
    install -m 0644 "$1" "$staged" && mv -fT -- "$staged" "$host/$launcher"
}
next=$(mktemp "$dir/.image.XXXXXXXX")
recover() {
    trap - EXIT
    echo "Update failed. Restoring previous programming image." >&2
    systemctl stop "$unit" || true
    replace_launcher "$backup.launcher"
    cp -p -- "$backup" "$next"
    mv -fT -- "$next" "$file"
    systemctl reset-failed "$unit" || true
    start_ready || echo "Previous image restored but service is unavailable" >&2
    exit 1
}
printf '%s\n' "$1" > "$next"
trap recover EXIT
systemctl stop "$unit"
idle
replace_launcher "$source_dir/$launcher"
mv -fT -- "$next" "$file"
start_ready
trap - EXIT
echo "Programming workspace ready with $1"

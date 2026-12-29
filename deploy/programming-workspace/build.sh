#!/usr/bin/env bash
# Build from a minimal, isolated context. Print only the immutable image ID on stdout.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
install -m 0755 "${EVA_NODE_BINARY:-/usr/bin/node}" "$stage/node"
install -m 0644 Dockerfile tools.py snapshot.py "$stage/"
docker build --pull=false --iidfile "$stage/id" "$stage" >&2
cat "$stage/id"
printf '\n'

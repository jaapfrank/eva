#!/usr/bin/env bash
# Run each migration cycle against an empty database in one disposable PostgreSQL instance.
set -euo pipefail
cd "$(dirname "$0")/../.."
export PYTHONPATH="$PWD/src:$PWD/development:$PWD"
image=docker.io/library/postgres@sha256:472efd9a66f2b2f1a5aeb18b28de74332e6ef88c2b93a1a5d812fb6db67a5f60
export POSTGRES_PASSWORD="$(python -c 'import secrets; print(secrets.token_hex(18))')"
container="$(docker run --rm -d -e POSTGRES_PASSWORD -p 127.0.0.1::5432 \
  --tmpfs /var/lib/postgresql/data "$image")"
trap 'docker stop --time 2 "$container" >/dev/null' EXIT
port="$(docker port "$container" 5432/tcp | cut -d: -f2)"
for attempt in {1..30}; do
  if docker exec "$container" pg_isready -h 127.0.0.1 -U postgres >/dev/null; then break; fi
  sleep 1
done
dsn="postgresql+psycopg://postgres:$POSTGRES_PASSWORD@127.0.0.1:$port"
unset POSTGRES_PASSWORD
for suite in delegated_work_store delegated_work_owner_service delegated_delivery_protocol telegram_backoff telegram_verified_reply home_effect_reply work_read_fallback; do
  database="eva2_4b_disposable_$suite"
  if [[ "$suite" == telegram_* || "$suite" == home_effect_reply ]]; then database="eva2_living_disposable_$suite"; fi
  docker exec "$container" createdb -U postgres "$database"
  EVA2_TEST_POSTGRES_DSN="$dsn/$database" python -m pytest -q "development/tests/postgres/test_$suite.py"
done

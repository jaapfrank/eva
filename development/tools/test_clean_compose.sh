#!/usr/bin/env bash
# Destructive cleanup is limited to this isolated CI project, never a user's installation.
set -euo pipefail

[[ "${COMPOSE_PROJECT_NAME:-}" =~ ^eva-compose-ci-[0-9]+-[0-9]+$ ]]
[[ "${GITHUB_ACTIONS:-}" == true ]]
export EVA_COMPOSE_HTTP_PORT=18765
export EVA_COMPOSE_HINDSIGHT_URL=http://127.0.0.1:8888
base=http://127.0.0.1:${EVA_COMPOSE_HTTP_PORT}
work="$(mktemp -d)"
trap 'docker compose down --volumes --remove-orphans; rm -rf -- "$work"' EXIT
report_failure() {
  docker compose ps --all || true
  # Only these synthetic CI containers, with even their local secrets filtered.
  docker compose logs --no-color --tail=45 schema core wizard postgres 2>&1 |
    sed -E 's#(postgresql[+a-z]*://[^: ]+):[^@ ]+@#\1:<redacted>@#g; s#[A-Za-z0-9_-]{48,}#<fixture-redacted>#g' || true
}
trap report_failure ERR

docker compose config --quiet
docker compose up -d --build
deadline=$((SECONDS + 180))
until curl --fail --silent --max-time 2 "$base/pair" -o /dev/null &&
  docker compose exec -T core python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:44710/healthz",timeout=2).read()' 2>/dev/null; do
  (( SECONDS < deadline )) || exit 1
  sleep 2
done

check_restricted_database() {
  docker compose exec -T core python - <<'PYROLE'
from pathlib import Path
import psycopg
root = Path("/var/lib/eva")
assert not Path("/run/eva-schema-admin").exists()
assert not Path("/run/eva-postgres").exists()
dsn = (root / "secrets/database-dsn").read_text().strip()
with psycopg.connect(dsn) as connection:
    row = connection.execute(
        "SELECT session_user, rolsuper, rolcreatedb, rolcreaterole, rolbypassrls, rolreplication "
        "FROM pg_catalog.pg_roles WHERE rolname=session_user"
    ).fetchone()
    assert row == ("eva_compose_core", False, False, False, False, False)
    connection.execute("SET LOCAL ROLE eva_runtime")
    assert connection.execute("SELECT current_user").fetchone() == ("eva_runtime",)
PYROLE
}
check_restricted_database
echo "Core is authenticated without the Compose schema administrator credential."

# Liveness is not a claim that the (deliberately unconfigured) provider works.
docker compose exec -T core python - <<'PY'
from urllib.error import HTTPError
from urllib.request import urlopen
try:
    urlopen("http://127.0.0.1:44710/readyz", timeout=10)
except HTTPError as error:
    assert error.code == 503
else:
    raise AssertionError("A clean installation without a provider must not claim Ready")
PY

code="$(docker compose exec -T wizard python -c 'from pathlib import Path; print(Path("/var/lib/eva-wizard/wizard/pairing-link.private.txt").read_text().splitlines()[0].split("=", 1)[1])')"
test -n "$code"
printf '{"code":"%s"}' "$code" > "$work/pair.json"
unset code
[[ "$(curl --silent --show-error --max-time 5 --output /dev/null --write-out '%{http_code}' \
  --header 'Content-Type: application/json' --data-binary @"$work/pair.json" \
  --cookie-jar "$work/cookies" "$base/internal/v1/appliance/pair")" == 204 ]]
[[ "$(curl --silent --show-error --max-time 5 --cookie "$work/cookies" \
  --output /dev/null --write-out '%{http_code}' "$base/internal/v1/dashboard/conversation")" == 200 ]]

docker compose restart wizard
deadline=$((SECONDS + 60))
until curl --fail --silent --max-time 2 --cookie "$work/cookies" "$base/beheer" -o /dev/null; do
  (( SECONDS < deadline )) || exit 1
  sleep 1
done
[[ "$(curl --silent --show-error --max-time 5 --cookie "$work/cookies" \
  --output /dev/null --write-out '%{http_code}' "$base/internal/v1/dashboard/conversation")" == 200 ]]
# Exercise the exact old administrator-file layout at the volume boundary,
# after stopping the application and without changing any persisted instance IDs.
docker compose stop core
docker compose run --rm --no-deps --entrypoint python schema - <<'PYLEGACY'
from pathlib import Path
from eva.operations.installer_identity_storage import atomic_write_private
legacy = Path("/run/eva-schema-admin/database-dsn").read_bytes()
atomic_write_private(Path("/var/lib/eva/secrets/database-dsn"), legacy)
PYLEGACY
docker compose run --rm --no-deps prepare
docker compose run --rm --no-deps schema
docker compose start core
deadline=$((SECONDS + 60))
until docker compose exec -T core python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:44710/healthz",timeout=2).read()' 2>/dev/null; do
  (( SECONDS < deadline )) || exit 1
  sleep 2
done
check_restricted_database

docker compose stop core postgres
curl --fail --silent --show-error --max-time 5 "$base/pair" -o /dev/null
[[ "$(curl --silent --show-error --max-time 5 --output /dev/null \
  --write-out '%{http_code}' "$base/herstel")" == 302 ]]
[[ "$(curl --silent --show-error --max-time 5 --cookie "$work/cookies" \
  --output "$work/recovery" --write-out '%{http_code}' "$base/herstel")" == 200 ]]
grep -q 'Lokaal herstel' "$work/recovery"
[[ "$(curl --silent --show-error --max-time 10 --cookie "$work/cookies" --header 'Accept: text/html' \
  --output "$work/offline" --write-out '%{http_code}' "$base/internal/v1/dashboard/conversation")" == 503 ]]
grep -q 'Eva is tijdelijk niet bereikbaar' "$work/offline"
echo "Clean Compose build, database bootstrap, Core liveness, local pairing after restart and offline recovery verified."

# Test the public rehearsal entry point using distinct immutable images.
# The failing CI image really exits at Core startup. No mock Docker or live state.
fixture_base="eva-compose:${COMPOSE_PROJECT_NAME}"
baseline="$(docker image inspect --format '{{.Id}}' "$fixture_base")"
docker build --quiet --build-arg "BASE=$fixture_base" -t "${COMPOSE_PROJECT_NAME}-working" -f - "$work" <<'DOCKER'
ARG BASE
FROM ${BASE}
LABEL org.eva.rehearsal.fixture="working"
DOCKER
docker build --quiet --build-arg "BASE=$fixture_base" -t "${COMPOSE_PROJECT_NAME}-failing" -f - "$work" <<'DOCKER'
ARG BASE
FROM ${BASE}
ENTRYPOINT ["/bin/sh", "-c", "if [ \"$1\" = core ]; then echo fixture-Core-exit-42 >&2; exit 42; fi; exec python -m eva.bootstrap.compose_appliance \"$@\"", "fixture"]
DOCKER
docker build --quiet --build-arg "BASE=$fixture_base" -t "${COMPOSE_PROJECT_NAME}-incompatible" -f - "$work" <<'DOCKER'
ARG BASE
FROM ${BASE}
USER 0:0
RUN echo '# rehearsal fixture changed the persistence contract' >> /opt/eva/src/eva/bootstrap/compose_appliance.py
USER 10001:10001
DOCKER
image_id() { docker image inspect --format '{{.Id}}' "${COMPOSE_PROJECT_NAME}-$1"; }
rehearse() { python3 development/tools/rehearse_compose_update.py "$baseline" "$(image_id "$1")" --wait 60; }
parent_containers="$(docker compose ps -a -q | sort)"
rehearse working | tee "$work/staged"
grep -q 'Both candidate services passed staging' "$work/staged"
result=0
rehearse failing > "$work/failed-stage" 2>&1 || result=$?
cat "$work/failed-stage"
[[ "$result" == 1 ]]
grep -q 'Candidate core: exited, exit code 42' "$work/failed-stage"
grep -q 'Verified exact baseline recovery' "$work/failed-stage"
result=0
rehearse incompatible > "$work/incompatible-stage" 2>&1 || result=$?
[[ "$result" == 2 ]]
grep -q 'Persistence contract changed' "$work/incompatible-stage"
[[ "$parent_containers" == "$(docker compose ps -a -q | sort)" ]]
[[ "$(curl --silent --show-error --max-time 5 --cookie "$work/cookies" --output /dev/null --write-out '%{http_code}' "$base/herstel")" == 200 ]]
echo "Exact image rehearsal, rejected startup, baseline recovery and unchanged existing Compose project verified."

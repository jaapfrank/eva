#!/usr/bin/env bash
# Destructive cleanup is limited to this isolated CI project, never a user's installation.
set -euo pipefail

[[ "${COMPOSE_PROJECT_NAME:-}" =~ ^eva-compose-ci-[0-9]+-[0-9]+$ ]]
[[ "${GITHUB_ACTIONS:-}" == true ]]
export EVA_COMPOSE_HTTP_PORT=18765
export EVA_COMPOSE_HINDSIGHT_URL=http://127.0.0.1:8888
base=http://127.0.0.1:${EVA_COMPOSE_HTTP_PORT}
work="$(mktemp -d)"
recovery_network=""
cleanup() {
  docker compose down --volumes --remove-orphans
  if [[ -n "$recovery_network" ]]; then docker network rm "$recovery_network"; fi
  rm -rf -- "$work"
}
trap cleanup EXIT
report_failure() {
  docker compose ps --all || true
  # Only these synthetic CI containers, with even their local secrets filtered.
  docker compose logs --no-color --tail=45 schema core wizard postgres 2>&1 |
    sed -E 's#(postgresql[+a-z]*://[^: ]+):[^@ ]+@#\1:<redacted>@#g; s#[A-Za-z0-9_-]{48,}#<fixture-redacted>#g' || true
}
trap report_failure ERR

docker compose config --quiet
# Exercise a private checkout without changing permissions outside the CI job.
# The resulting image must run as the unprivileged user with read-only code.
(
  source_file=src/eva/adapters/postgres/telegram_ingress.py
  original_mode=$(stat -c '%a' "$source_file")
  trap 'chmod "$original_mode" "$source_file"' EXIT
  chmod 0600 "$source_file"
  docker compose build core
)
docker compose up -d --no-build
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
import os
assert os.geteuid() == 10001
for directory in ("src", "deploy"):
    for path in (Path("/opt/eva") / directory).rglob("*"):
        assert os.access(path, os.R_OK) and not os.access(path, os.W_OK), path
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

# Check the host install path in a distinct empty database in this isolated
# CI cluster. It cannot change the active Compose installation's owner.
docker compose run --rm --no-deps --entrypoint python schema - <<'PYHOST'
from pathlib import Path
from uuid import uuid4

import psycopg

from eva.operations.appliance_database_install import ensure_host_owner, install_host_database

admin = Path("/run/eva-schema-admin/database-dsn").read_text().strip()
assert admin.endswith("@postgres:5432/eva2")
other = admin.removesuffix("/eva2") + "/eva_host_installer_ci"
with psycopg.connect(admin, autocommit=True) as db:
    db.execute("CREATE DATABASE eva_host_installer_ci")
    try:
        ids = {key: str(uuid4()) for key in ("tenant_id", "installation_id", "principal_id", "binding_id")}
        ini = Path("/opt/eva/deploy/alembic.ini")
        install_host_database(other, alembic_ini=ini)
        first = "synthetic-host-owner-dashboard-token"
        assert ensure_host_owner(other, ids=ids, access_token=first, owner_label="Host test owner") is True
        install_host_database(other, alembic_ini=ini)
        assert ensure_host_owner(other, ids=ids, access_token=first, owner_label="Host test owner") is False
        with psycopg.connect(other) as inspected:
            assert inspected.execute("SELECT COUNT(*) FROM eva_core.principal_bindings").fetchone() == (1,)
    finally:
        db.execute("DROP DATABASE eva_host_installer_ci")
print("Checked host schema bootstrap and preserved its initialized owner on a second pass.")
PYHOST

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


# Opt in to the same file-only contract operators use, with a synthetic
# loopback provider. Only the CI override replaces the model endpoint.
export EVA_COMPOSE_MODEL_LEASE_DIR="$work/model-lease"
install -d -m 0750 "$EVA_COMPOSE_MODEL_LEASE_DIR"
sudo chgrp 65532 "$EVA_COMPOSE_MODEL_LEASE_DIR"
lease="$EVA_COMPOSE_MODEL_LEASE_DIR/auth.json"
printf '%s\n' '{"contract":"EvaModelAccessLease/v1","access_token":"fixture-compose-model-access","account_id":"fixture-compose-account","source_sha256":"0000000000000000000000000000000000000000000000000000000000000000"}' > "$lease"
chmod 0640 "$lease"
sudo chown 1000:65532 "$lease"
provider_compose() {
  docker compose -f compose.yaml -f compose.model.yaml \
    -f development/tools/compose_provider_fixture.yaml "$@"
}
provider_compose config --format json | python3 -c '
import json, sys
services = json.load(sys.stdin)["services"]
def sees_lease(service):
    return any(mount.get("target") == "/run/eva/model-lease" for mount in service.get("volumes", []))
assert {name for name, service in services.items() if sees_lease(service)} == {"core"}
assert [m["read_only"] for m in services["core"]["volumes"] if m["target"] == "/run/eva/model-lease"] == [True]
assert set(services["core"]["networks"]) == {"database"}
'
provider_compose up -d --no-deps --force-recreate core
deadline=$((SECONDS + 60))
until docker compose exec -T core python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:44710/readyz",timeout=3).read()' 2>/dev/null; do
  (( SECONDS < deadline )) || exit 1
  sleep 2
done
# Directory binding must also see an atomic lease replacement, never only
# the first mounted inode.
mv -- "$lease" "$EVA_COMPOSE_MODEL_LEASE_DIR/pending.json"
docker compose exec -T core python - <<'PYMISSING'
from urllib.error import HTTPError
from urllib.request import urlopen
try:
    urlopen("http://127.0.0.1:44710/readyz", timeout=5)
except HTTPError as error:
    assert error.code == 503
else:
    raise AssertionError("Healthy memory alone is not model readiness")
PYMISSING
mv -- "$EVA_COMPOSE_MODEL_LEASE_DIR/pending.json" "$lease"
docker compose exec -T core python - <<'PYPROVIDER'
import json
import re
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import psycopg
from eva.adapters.postgres.operational_timeline import external_timeline_scope

base = "http://127.0.0.1:44710"
root = Path("/var/lib/eva")
private = root / "private"
secret = root / "secrets"
instance = json.loads((private / "compose-instance.json").read_text())
token = (secret / "dashboard-token").read_text().strip()
question = "Kun je de geïsoleerde modelproef bevestigen?"
assert urlopen(base + "/readyz", timeout=5).status == 200
request = Request(
    base + "/internal/v1/dashboard/conversation/respond",
    headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
    data=json.dumps({"text": question}).encode(),
)
try:
    with urlopen(request, timeout=30) as reply:
        response = json.load(reply)
except HTTPError as error:
    detail = error.read(2048).decode("utf-8", errors="replace")
    detail = re.sub(r"(?:postgresql|http)[^\s\"]+", "<address-redacted>", detail)
    detail = re.sub(r"[A-Za-z0-9_=-]{24,}", "<id-redacted>", detail)
    raise AssertionError(f"Isolated provider turn returned HTTP {error.code}: {detail[:450]}") from None
assert re.fullmatch(r"Mijn proefcode is [a-f0-9]{16}\.", response["text"])
scope = external_timeline_scope(instance["tenant_id"], instance["installation_id"], "fixture scope missing")
with psycopg.connect((secret / "database-dsn").read_text().strip()) as connection:
    connection.execute("SET LOCAL ROLE eva_runtime")
    connection.execute("SELECT set_config('eva.tenant_id', %s, true), set_config('eva.installation_id', %s, true)",
                       (str(scope.tenant_id), str(scope.installation_id)))
    rows = connection.execute(
        "SELECT event_type, payload->'data'->>'text' "
        "FROM eva_core.operational_events "
        "WHERE payload->'data'->>'message_id'=%s AND event_type IN ('INGRESS_COMMITTED','REPLY_COMMITTED') "
        "ORDER BY sequence", (response["message_id"],),
    ).fetchall()
assert rows == [("INGRESS_COMMITTED", question), ("REPLY_COMMITTED", response["text"])]
print("Configured synthetic provider replied through Core; ingress and reply recorded in PostgreSQL.")
PYPROVIDER
docker compose exec -T wizard python -c 'from pathlib import Path; assert not Path("/run/eva/model-lease").exists()'
# The fixture is isolated from the wizard. Snapshot the real journal before
# switching back to the ordinary network. Never echo IDs, text or cookies.
paired_journal() {
  docker compose exec -T postgres psql -X -qAt -v ON_ERROR_STOP=1 -U postgres -d eva2 -v exclude="${1:-}" <<'SQL'
WITH turns AS (
  SELECT sequence, event_type, payload->'data'->>'message_id' AS message, to_jsonb(e) AS entry
  FROM eva_core.operational_events e WHERE event_type IN ('INGRESS_COMMITTED','REPLY_COMMITTED')
    AND (:'exclude' = '' OR payload->'data'->>'message_id' IS DISTINCT FROM :'exclude')
), binding AS (
  SELECT to_jsonb(b) AS entry FROM eva_core.principal_bindings b
)
SELECT encode(sha256(convert_to(jsonb_build_array(
  (SELECT jsonb_agg(entry ORDER BY sequence) FROM turns), (SELECT entry FROM binding)
)::text, 'UTF8')), 'hex')
WHERE (SELECT count(*) FROM binding) = 1
  AND (SELECT count(DISTINCT message) FROM turns) = 1 AND (SELECT count(message) FROM turns) = 2
  AND (SELECT array_agg(event_type::text ORDER BY sequence) FROM turns)
    = ARRAY['INGRESS_COMMITTED','REPLY_COMMITTED'];
SQL
}
original_journal="$(paired_journal)"
[[ "$original_journal" =~ ^[0-9a-f]{64}$ ]]
docker compose up -d --no-deps --force-recreate core

check_paired_conversation() {
  local deadline=$((SECONDS + 60))
  until [[ "$(curl --silent --max-time 5 --cookie "$work/cookies" -o /dev/null \
    --write-out '%{http_code}' "$base/internal/v1/dashboard/conversation")" == 200 ]]; do
    (( SECONDS < deadline )) || return 1
    sleep 2
  done
  [[ "$(paired_journal "$@")" == "$original_journal" ]]
}
check_recovery_page() {
  [[ "$(curl --silent --show-error --max-time 5 --output /dev/null \
    --write-out '%{http_code}' "$base/herstel")" == 302 ]]
  [[ "$(curl --silent --show-error --max-time 5 --cookie "$work/cookies" \
    --output "$work/recovery" --write-out '%{http_code}' "$base/herstel")" == 200 ]]
  grep -q 'Lokaal herstel' "$work/recovery"
}
check_offline_conversation() {
  [[ "$(curl --silent --show-error --max-time 10 --cookie "$work/cookies" --header 'Accept: text/html' \
    --output "$work/offline" --write-out '%{http_code}' "$base/internal/v1/dashboard/conversation")" == 503 ]]
  grep -q 'Eva is tijdelijk niet bereikbaar' "$work/offline"
}
check_paired_conversation
check_recovery_page

# Stop only PostgreSQL while the same Core container/process remains live.
# A browser should see the local recovery document, not a broken cockpit.
core_id="$(docker compose ps -q core)"
core_start="$(docker inspect --format '{{.State.StartedAt}}' "$core_id")"
docker compose stop postgres
docker compose exec -T core python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:44710/healthz",timeout=3).read()'
[[ "$(curl --silent --show-error --max-time 10 --cookie "$work/cookies" --header 'Accept: text/html' \
  --output "$work/database-offline-html" --write-out '%{http_code}' "$base/internal/v1/dashboard/conversation")" == 503 ]]
grep -q 'Eva is tijdelijk niet bereikbaar' "$work/database-offline-html"
[[ "$(curl --silent --show-error --max-time 10 --cookie "$work/cookies" --header 'Accept: application/json' \
  --output "$work/database-offline-json" --write-out '%{http_code}' "$base/internal/v1/dashboard/conversation")" == 503 ]]
grep -q 'Core conversation storage unavailable' "$work/database-offline-json"
curl --fail --silent --show-error --max-time 5 "$base/pair" -o /dev/null
check_recovery_page
docker compose start postgres
check_paired_conversation
[[ "$(docker compose ps -q core)" == "$core_id" ]]
[[ "$(docker inspect --format '{{.State.StartedAt}}' "$core_id")" == "$core_start" ]]
echo "PostgreSQL-only outage: live Core showed recovery, restored the existing paired session without a Core restart."

# Stop only Core. Keep the paired browser, wizard and database alive.
postgres_id="$(docker compose ps -q postgres)"
postgres_start="$(docker inspect --format '{{.State.StartedAt}}' "$postgres_id")"
docker compose stop core
check_recovery_page
check_offline_conversation
[[ "$(paired_journal)" == "$original_journal" ]]
docker compose start core
check_paired_conversation
[[ "$(docker compose ps -q postgres)" == "$postgres_id" ]]
[[ "$(docker inspect --format '{{.State.StartedAt}}' "$postgres_id")" == "$postgres_start" ]]
echo "Core-only outage: recovered the paired session, binding and exact two journal events."

# Start a fresh test provider without a conversation or memory bank. Only
# Core can supply the prior exchange. The browser sends no code or history.
provider_compose up -d --no-deps --force-recreate core
deadline=$((SECONDS + 60))
until docker compose exec -T core python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:44710/readyz",timeout=3).read()' 2>/dev/null; do
  (( SECONDS < deadline )) || exit 1
  sleep 2
done
# Keep the fixture off the ordinary application network and the wizard off
# the database network. The temporary bridge has no external route.
recovery_network="$(docker network create --internal "$COMPOSE_PROJECT_NAME-recovery")"
docker network connect --alias core "$recovery_network" "$(docker compose ps -q core)"
docker network connect "$recovery_network" "$(docker compose ps -q wizard)"
check_paired_conversation
followup_url="$base/internal/v1/dashboard/conversation/respond"
followup_body='{"text":"Welke proefcode gaf je mij zojuist?"}'
[[ "$(curl --silent --show-error --max-time 5 --output /dev/null --write-out '%{http_code}' \
  --header "Origin: $base" --header 'Content-Type: application/json' --data "$followup_body" "$followup_url")" == 401 ]]
[[ "$(paired_journal)" == "$original_journal" ]]
curl --silent --show-error --fail --max-time 35 --cookie "$work/cookies" --header "Origin: $base" \
  --header 'Content-Type: application/json' --data "$followup_body" "$followup_url" --output "$work/followup"
docker compose exec -T postgres psql -X -qAt -v ON_ERROR_STOP=1 -U postgres -d eva2 > "$work/turns" <<'SQL'
SELECT jsonb_agg(jsonb_build_array(event_type, payload->'data'->>'message_id', payload->'data'->>'text',
  payload->'data'->>'principal_id', payload->'data'->>'conversation_id') ORDER BY sequence)
FROM eva_core.operational_events WHERE event_type IN ('INGRESS_COMMITTED','REPLY_COMMITTED');
SQL
python3 - "$work" <<'PYRECOVERY'
import json
from pathlib import Path
import re
import sys

work = Path(sys.argv[1])
response = json.loads((work / "followup").read_bytes())
turns = json.loads((work / "turns").read_bytes())
assert len(turns) == 4
second = response["message_id"]
prior = [row for row in turns if row[1] != second]
current = [row for row in turns if row[1] == second]
assert len(prior) == len(current) == 2
first = prior[0][1]
assert all(prior[0][3:]) and all(row[3:] == prior[0][3:] for row in turns)
assert first and second and first != second
proof = re.fullmatch(r"Mijn proefcode is ([a-f0-9]{16})\.", prior[1][2])
assert proof and response["text"] == f"De vorige code was {proof[1]}."
assert [row[:3] for row in prior + current] == [
    ["INGRESS_COMMITTED", first, "Kun je de geïsoleerde modelproef bevestigen?"],
    ["REPLY_COMMITTED", first, prior[1][2]],
    ["INGRESS_COMMITTED", second, "Welke proefcode gaf je mij zojuist?"],
    ["REPLY_COMMITTED", second, response["text"]],
]
(work / "second-id").write_text(second)
PYRECOVERY
second_id="$(cat "$work/second-id")"
[[ "$(paired_journal "$second_id")" == "$original_journal" ]]
echo "After both outages only the paired browser recovered the prior code, with exactly two exchanges."

# Restore the stock topology for the combined outage and update rehearsal.
docker network disconnect "$recovery_network" "$(docker compose ps -q wizard)"
docker network disconnect "$recovery_network" "$(docker compose ps -q core)"
docker network rm "$recovery_network"
recovery_network=""
docker compose up -d --no-deps --force-recreate core
check_paired_conversation "$second_id"
docker compose stop core postgres
curl --fail --silent --show-error --max-time 5 "$base/pair" -o /dev/null
check_recovery_page
check_offline_conversation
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

# Exercise the opt-in updater on the already-existing CI project, not on the
# disposable rehearsal stack. A stopped service is refused before any change.
runtime_update() {
  python3 development/tools/update_compose_runtime.py --apply --wait 45 \
    "$COMPOSE_PROJECT_NAME" "$1" "$2"
}
working="$(image_id working)"
failing="$(image_id failing)"
incompatible="$(image_id incompatible)"
runtime_update "$baseline" "$working" > "$work/not-healthy" 2>&1 && exit 1
[[ "$(docker image inspect --format '{{.Id}}' "$fixture_base")" == "$baseline" ]]
docker compose up -d --wait --wait-timeout 60 --no-build --pull never

active_support="$(for service in postgres schema prepare; do docker compose ps --all -q "$service"; done)"
before_wizard="$(docker compose ps --all -q wizard)"
runtime_update "$baseline" "$incompatible" > "$work/refused" 2>&1 && exit 1
grep -q 'persistence contract differs' "$work/refused"
runtime_update "$baseline" "$working" > "$work/switched" 2>&1 || { cat "$work/switched"; exit 1; }
grep -q 'Exact candidate healthy on the existing project.' "$work/switched"
[[ "$(docker compose ps --all -q wizard)" != "$before_wizard" ]]
preserved_wizard="$(docker compose ps --all -q wizard)"
result=0
runtime_update "$working" "$failing" > "$work/recovered" 2>&1 || result=$?
[[ "$result" == 1 ]] || { cat "$work/recovered"; exit 1; }
grep -q 'Candidate rejected; exact baseline recovered on the existing project.' "$work/recovered"
[[ "$(docker compose ps --all -q wizard)" == "$preserved_wizard" ]]
[[ "$(for service in postgres schema prepare; do docker compose ps --all -q "$service"; done)" == "$active_support" ]]
[[ "$(docker image inspect --format '{{.Id}}' "$fixture_base")" == "$working" ]]
curl --fail --silent --show-error --max-time 5 --cookie "$work/cookies" "$base/herstel" -o /dev/null
echo "Verified a guarded runtime update and exact rollback on the already-running Compose project."

# Lose the client receipt immediately after the real Docker daemon mutates
# the project tag. Exact recovery must not restart any existing service.
before_tag_recovery="$(for service in postgres schema prepare core wizard; do docker compose ps --all -q "$service"; done)"
python3 - "$COMPOSE_PROJECT_NAME" "$working" "$baseline" <<'PY'
import functools
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path("development/tools").resolve()))
import update_compose_runtime as updater

project, baseline, candidate = sys.argv[1:]
original = updater.command
expected_args = ("docker", "image", "tag", candidate, f"eva-compose:{project}")
lost_receipt = False

@functools.wraps(original)
def command(*args, **kwargs):
    global lost_receipt
    result = original(*args, **kwargs)
    if args == expected_args and not lost_receipt:
        lost_receipt = True
        assert updater.image_id(expected_args[-1]) == candidate
        raise subprocess.TimeoutExpired(args, 1)
    return result

updater.command = command
assert updater.update(project, baseline, candidate, 45) == 1
assert lost_receipt and updater.image_id(expected_args[-1]) == baseline
PY
[[ "$(for service in postgres schema prepare core wizard; do docker compose ps --all -q "$service"; done)" == "$before_tag_recovery" ]]
curl --fail --silent --show-error --max-time 5 --cookie "$work/cookies" "$base/herstel" -o /dev/null
echo "Recovered the exact project tag after an unacknowledged real write without replacing any container."

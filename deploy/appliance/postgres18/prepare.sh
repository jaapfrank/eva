#!/bin/bash
# Offline conversion only. Never starts or stops any installed service.
# Run from a fresh private directory as root, after quiescing the appliance.
set -eEuo pipefail
umask 077
here=$(dirname "$(realpath "$0")")
test "$(stat -c '%u:%a' .)" = '0:700'
test ! -e snapshot
test ! -e hs.pass
test ! -e hs.url
for service in eva2-local-hindsight eva2-local-postgres; do
 test "$(docker inspect "$service" -f '{{.State.Status}}:{{.State.ExitCode}}')" = 'exited:0'
 consumers=$(docker ps -q --filter "volume=$service")
 test -z "$consumers"
 test "$(docker volume inspect "$service" -f '{{.Name}}')" = "$service"
done
test "$(docker inspect eva2-local-postgres -f '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Name}}{{end}}{{end}}')" = eva2-local-postgres
test "$(docker inspect eva2-local-hindsight -f '{{range .Mounts}}{{if eq .Destination "/home/hindsight/.pg0"}}{{.Name}}{{end}}{{end}}')" = eva2-local-hindsight
test -r /var/lib/eva2-local/pg-secret/postgres-password
volumes=$(docker volume ls -q)
if grep -qx eva2-local-pg18 <<<"$volumes"; then
 echo "Refusing to overwrite an existing PG18 volume" >&2
 exit 1
fi
snap(){
 local dir=$1
 mkdir -m700 "$dir"
 # Compare timestamp text in the same zone even when the clusters have different defaults.
 docker exec -e PGTZ=UTC "$pg" pg_dump -h /tmp -U postgres -d eva2 -Fc -Z0 -w </dev/null >"$dir/eva2.dump"
 docker exec "$pg" pg_dumpall -h /tmp -U postgres --roles-only --no-role-passwords </dev/null |grep -E '^(CREATE|ALTER) ROLE eva_(backup|migrator|runtime|dbos)\b' >"$dir/roles.sql"
 test "$(wc -l <"$dir/roles.sql")" -eq 8
 docker exec -i "$hs" python - <<'PY' >"$dir/hindsight.dump"
import os,subprocess,json,pathlib,sys
cfg=json.loads((pathlib.Path.home()/'.pg0/instances/hindsight/instance.json').read_text())
bin=pathlib.Path.home()/'.pg0/installation/18.1.0/bin/pg_dump'
sys.exit(subprocess.run([bin,'-h','127.0.0.1','-p','5432','-U',cfg['username'],'-d',cfg['database'],'-w','--no-owner','--no-acl','-Fc','-Z0'],env={**os.environ,'PGPASSWORD':cfg['password'],'PGTZ':'UTC'}).returncode)
PY
 test -s "$dir/hindsight.dump"
 test -s "$dir/eva2.dump"
}
sql(){ docker exec -i "$target" psql -X -U postgres -v ON_ERROR_STOP=1 -qAt -d "$@"; }
wait_pg(){
 for i in {1..70};do if docker exec "$target" pg_isready -h 127.0.0.1 -p 5432 -U postgres -d eva2 </dev/null >/dev/null;then return 0;fi;sleep 1;done;return 1
}
restore(){
 local dir=$1
 test "$(sql eva2 -c "select current_setting('server_version_num'),to_regnamespace('eva_core') is null,not exists(select from pg_database where datname='hindsight')" </dev/null)" = "180007|t|t"
 sql eva2 <"$dir/roles.sql"
 sql eva2 <<'SQL'
CREATE ROLE hindsight LOGIN NOSUPERUSER NOINHERIT NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE DATABASE hindsight OWNER hindsight TEMPLATE template0 LC_COLLATE 'C.UTF-8' LC_CTYPE 'C.UTF-8';
REVOKE CONNECT ON DATABASE eva2, postgres, template1, hindsight FROM PUBLIC;
GRANT CONNECT ON DATABASE hindsight TO hindsight;
SQL
 python3 -c 'from pathlib import Path;import re;pw=Path("hs.pass").read_text().strip();assert re.fullmatch("[a-f0-9]{64}",pw);print("ALTER ROLE hindsight PASSWORD "+chr(39)+pw+chr(39)+";")' |sql hindsight
 sql hindsight -c "CREATE EXTENSION vector; CREATE EXTENSION pg_trgm; CREATE EXTENSION btree_gin;" </dev/null
 docker exec -i "$target" pg_restore -U postgres -d eva2 --exit-on-error --single-transaction <"$dir/eva2.dump"
 docker exec -i "$target" pg_restore -U postgres -l <"$dir/hindsight.dump" |grep -vE ' (EXTENSION |COMMENT - EXTENSION )' >"$dir/filtered.list"
 docker cp "$dir/filtered.list" "$target:/tmp/restore18.list"
 docker exec -i "$target" pg_restore -U postgres -d hindsight --role=hindsight --no-owner --no-acl --use-list=/tmp/restore18.list --single-transaction --exit-on-error <"$dir/hindsight.dump"
 for db in eva2 hindsight;do
  test "$(sql "$db" -c "select count(*) from pg_index where not indisvalid or not indisready" </dev/null)" = 0
  docker exec -i "$target" pg_restore --data-only --file=- <"$dir/$db.dump" |python3 "$here/inventory.py" >"$dir/$db.src"
  docker exec -e PGTZ=UTC "$target" pg_dump -U postgres -d "$db" -w --data-only </dev/null |python3 "$here/inventory.py" >"$dir/$db.dst"
  cmp "$dir/$db.src" "$dir/$db.dst"
  sql "$db" -c 'ANALYZE' </dev/null
 done
 test "$(sql eva2 -c "select has_database_privilege('hindsight','eva2','connect'),has_database_privilege('hindsight','postgres','connect'),has_database_privilege('hindsight','hindsight','connect')" </dev/null)" = "f|f|t"
 test "$(sql eva2 -c "select count(*) from pg_roles where rolname in ('eva_migrator','eva_backup','eva_runtime','eva_dbos') and not rolcanlogin and not rolsuper and not rolbypassrls and not rolcreaterole and not rolcreatedb and not rolinherit and not rolreplication" </dev/null)" = 4
 test "$(sql hindsight -c "select count(*) from async_operations where status not in ('completed','failed','cancelled')" </dev/null)" = 0
 test "$(sql hindsight -c "select count(*) from pg_tables where schemaname='public' and tableowner<>'hindsight'" </dev/null)" = 0
 test "$(sql eva2 -c "select count(*) from eva_core.restore_activation where held or target_database_oid is distinct from (select oid from pg_database where datname=current_database()) or coalesce(release_authority_sha256,'')=''" </dev/null)" = 0
 echo "checked restore for both databases"
}

# Copy the stopped databases to RAM. No API, model, credentials or LAN.
cleanup(){
 for id in "${target:-}" "${hs:-}" "${pg:-}"; do
  if [[ "$id" =~ ^[0-9a-f]{64}$ ]]; then docker stop -t 60 "$id" </dev/null >/dev/null || true; fi
 done
}
target= hs= pg=
trap cleanup EXIT
pg=$(docker run --rm -d --network none --user 999 -v eva2-local-postgres:/old:ro \
 --tmpfs /var/lib/postgresql/data:rw,uid=999,gid=999,mode=0700,size=2g --entrypoint sh \
 "$(docker inspect eva2-local-postgres -f '{{.Image}}')" -ec '
 test ! -f /old/postmaster.pid
 cp -a /old/. "$PGDATA/"
 exec postgres -D "$PGDATA" -k /tmp
 ' - </dev/null)
hs=$(docker run --rm -d --network none -v eva2-local-hindsight:/old:ro \
 --tmpfs /home/hindsight/.pg0:rw,uid=1000,gid=1000,mode=0700,exec,size=1g --entrypoint sh \
 "$(docker inspect eva2-local-hindsight -f '{{.Image}}')" -ec '
 test ! -f /old/instances/hindsight/data/postmaster.pid
 cp -a /old/. /home/hindsight/.pg0/
 cd /home/hindsight/.pg0
 export LD_LIBRARY_PATH=/home/hindsight/.pg0/installation/18.1.0/lib
 exec installation/18.1.0/bin/postgres -D /home/hindsight/.pg0/instances/hindsight/data -p 5432 -k /tmp
 ' - </dev/null)
for i in {1..60};do
 if docker exec "$pg" pg_isready -h /tmp -U postgres -d eva2 </dev/null >/dev/null &&
    docker exec "$hs" /home/hindsight/.pg0/installation/18.1.0/bin/pg_isready -h 127.0.0.1 -p 5432 </dev/null >/dev/null;then break;fi
 sleep 1
done
snap snapshot
openssl rand -hex 32 >hs.pass
printf 'postgresql://hindsight:%s@postgres:5432/hindsight\n' "$(cat hs.pass)" >hs.url
docker volume create eva2-local-pg18 >/dev/null
target=$(docker run -d --rm --network none -v eva2-local-pg18:/var/lib/postgresql \
 -e POSTGRES_DB=eva2 -e POSTGRES_PASSWORD_FILE=/run/pass \
 -v /var/lib/eva2-local/pg-secret/postgres-password:/run/pass:ro \
 eva-postgres:18.7-vector1.0.0 postgres -c shared_buffers=64MB -c plan_cache_mode=force_custom_plan </dev/null)
wait_pg
restore snapshot
test "$(sql hindsight -c "select extversion from pg_extension where extname='vector'" </dev/null)" = 1.0.0
docker exec --user postgres "$target" sh -ec '
 printf "%s\n" "local all all trust" "host eva2 postgres all scram-sha-256" "host hindsight hindsight all scram-sha-256" >"$PGDATA/pg_hba.conf"
' </dev/null
test "$(sql postgres -c "select count(*) from pg_hba_file_rules where error is not null" </dev/null)" = 0
docker stop -t 60 "$target" </dev/null >/dev/null
target=
echo "eva2-local-pg18 vector=1.0.0" >shared-postgres-18

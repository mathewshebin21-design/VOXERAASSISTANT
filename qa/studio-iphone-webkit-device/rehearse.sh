#!/usr/bin/env bash
set -euo pipefail
umask 077
root="$PWD"
fixture_home="$(mktemp -d "$RUNNER_TEMP/voxera-saas-run.XXXXXX")"
api="$root/baseline/services/api"
web="$root/baseline/apps/previews"
pids=()
cleanup() {
    local status=$?
    if [[ "$status" != 0 ]]; then
        for f in "$fixture_home/api.log" "$fixture_home/web.log"; do
            if [[ -f "$f" ]]; then tail -n 30 "$f" >&2; fi
        done
    fi
    for pid in "${pids[@]}"; do kill -TERM "$pid" 2>/dev/null || true; done
    for _ in {1..12}; do
        local alive=false
        for pid in "${pids[@]}"; do if kill -0 "$pid" 2>/dev/null; then alive=true; fi; done
        if [[ "$alive" == false ]]; then break; fi
        sleep .25
    done
    for pid in "${pids[@]}"; do kill -KILL "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; done
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

sql() {
    local password=$1
    shift
    env -i PATH="$PATH" HOME="$fixture_home" PGPASSWORD="$password" PGCONNECT_TIMEOUT=5 \
        psql -X --no-password -v ON_ERROR_STOP=1 -h 127.0.0.1 -p 5432 "$@"
}
test "$(sql postgres-ci-only -U postgres -d postgres -Atc "select current_database(), session_user,
   current_setting('server_version_num')::int/10000,
   (select count(*)=0 from pg_database where datname in ('voxera','voxera_test'))::text")" = 'postgres|postgres|16|true'
sql postgres-ci-only -U postgres -d postgres -f "$api/deploy/init-roles.sql"
test "$(sql owner-dev-only -U voxera_owner -d voxera -Atc "select current_database(),session_user")" = 'voxera|voxera_owner'
test "$(sql app-dev-only -U voxera_app -d voxera -Atc "select current_database(), session_user,
    (not rolsuper and not rolbypassrls)::text from pg_roles where rolname=session_user")" = 'voxera|voxera_app|true'
api_env=(
    PATH="$PATH" HOME="$fixture_home" PYTHONDONTWRITEBYTECODE=1 VOXERA_ENV=test
    VOXERA_JWT_SECRET=ci-only-secret-ci-only-secret-ci-only-1234
    VOXERA_DATABASE_URL=postgresql+psycopg://voxera_app:app-dev-only@127.0.0.1:5432/voxera
    VOXERA_MIGRATION_DATABASE_URL=postgresql+psycopg://voxera_owner:owner-dev-only@127.0.0.1:5432/voxera
    VOXERA_MEDIA_ENABLED=false VOXERA_SIP_ENABLED=false
    VOXERA_LIVE_LLM_TOKENS_PER_ORG_MONTH=0 VOXERA_LIVE_LLM_TOKENS_GLOBAL_MONTH=0
    VOXERA_LIVE_TTS_CHARS_PER_ORG_MONTH=0 VOXERA_LIVE_TTS_CHARS_GLOBAL_MONTH=0
    HTTP_PROXY=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9 NO_PROXY=localhost,127.0.0.1
)
(
    cd "$api"
    env -i "${api_env[@]}" .venv/bin/python -c 'from alembic.config import Config; from alembic.script import ScriptDirectory; assert ScriptDirectory.from_config(Config("alembic.ini")).get_heads() == ["0016"]'
    env -i "${api_env[@]}" .venv/bin/alembic upgrade 0016
)
test "$(sql owner-dev-only -U voxera_owner -d voxera -Atc 'select version_num from alembic_version')" = 0016
(
    cd "$api"
    exec env -i "${api_env[@]}" .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
) >"$fixture_home/api.log" 2>&1 &
pids+=("$!")
(
    cd "$web"
    exec env -i PATH="$PATH" HOME="$fixture_home" NEXT_TELEMETRY_DISABLED=1 \
        VOXERA_API_URL=http://127.0.0.1:8000 HTTP_PROXY=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9 \
        NO_PROXY=localhost,127.0.0.1 NODE_USE_ENV_PROXY=1 \
        node node_modules/next/dist/bin/next start -H 127.0.0.1 -p 3000
) >"$fixture_home/web.log" 2>&1 &
pids+=("$!")
for url in http://127.0.0.1:8000/healthz http://127.0.0.1:8000/readyz http://127.0.0.1:3000/start; do
    curl --noproxy '*' -fsS --retry 20 --retry-connrefused --retry-delay 1 --max-time 5 "$url" >/dev/null
done
test "$(curl --noproxy '*' -fsS http://127.0.0.1:8000/readyz)" = '{"status":"ready","profile":"studio-text-only-v1"}'
openssl req -x509 -newkey rsa:2048 -nodes -keyout "$fixture_home/local.key" -out "$fixture_home/local.crt" \
    -subj /CN=localhost -addext subjectAltName=DNS:localhost -days 1 >/dev/null 2>&1
env -i PATH="$PATH" HOME="$fixture_home" node "$root/ci-source/qa/studio-iphone-webkit-device/local-tls.cjs" \
    "$fixture_home/local.key" "$fixture_home/local.crt" >"$fixture_home/tls.log" 2>&1 &
pids+=("$!")
curl --noproxy '*' --cacert "$fixture_home/local.crt" -fsS --retry 12 --retry-connrefused --retry-delay 1 \
    --max-time 5 https://localhost:3443/start >/dev/null
(
    cd "$web"
    env -i PATH="$PATH" HOME="$fixture_home" \
        NODE_PATH="$RUNNER_TEMP/voxera-pw/node_modules" PLAYWRIGHT_BROWSERS_PATH="$RUNNER_TEMP/voxera-browsers" \
        BASE_URL=https://localhost:3443 VOXERA_STUDIO_IPHONE_WEBKIT_SCOPE=disposable-pg0016 \
        node "$root/ci-source/qa/studio-iphone-webkit-device/webkit.mjs"
)
counts="$(sql owner-dev-only -U voxera_owner -d voxera -Atc "
    SELECT (SELECT count(*) FROM users), (SELECT count(*) FROM organizations),
           (SELECT count(*) FROM auth_sessions), (SELECT count(*) FROM calls),
           (SELECT count(*) FROM agent_flows), (SELECT count(*) FROM appointments),
           (SELECT count(*) FROM caller_messages), (SELECT count(*) FROM voice_test_sessions),
           (SELECT count(*) FROM flow_sessions), (SELECT count(*) FROM flow_tests),
           (SELECT count(*) FROM usage_events), (SELECT count(*) FROM live_reservations),
           (SELECT count(*) FROM staff_notification_outbox), (SELECT count(*) FROM staff_notification_attempts),
           (SELECT count(*) FROM call_events)")"
if [[ "$counts" != '0|0|0|0|0|0|0|0|0|0|0|0|0|0|0' ]]; then
    printf 'Failed synthetic cleanup (users|orgs|sessions|calls|flows|appointments|messages|voice-sessions|flow-sessions|flow-tests|usage|reservations|outbox|attempts|events): %s\n' "$counts" >&2
    exit 1
fi
echo 'PASS: schema 0016 combined pair synthetic cleanup, 15 fixture tables; no carrier, provider or payment.'
for pid in "${pids[@]}"; do kill -TERM "$pid" 2>/dev/null || true; done
for pid in "${pids[@]}"; do wait "$pid" 2>/dev/null || true; done
pids=()
sql postgres-ci-only -U postgres -d postgres -c 'DROP DATABASE voxera WITH (FORCE)'
sql postgres-ci-only -U postgres -d postgres -c 'DROP DATABASE voxera_test WITH (FORCE)'
test "$(sql postgres-ci-only -U postgres -d postgres -Atc "select count(*) from pg_database where datname in ('voxera','voxera_test')")" = 0
echo 'PASS: both disposable databases removed.' 

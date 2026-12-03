#!/usr/bin/env bash
# Sourced only by the guarded ephemeral PostgreSQL test; not a product writer.
(
    set -euo pipefail
    db=voxera_faq_ledger_fixture
    [[ "$(client -d "$db" -At -c "select current_database(), current_user, to_regclass('public.faq_publication_heads') IS NOT NULL")" == \
       'voxera_faq_ledger_fixture|postgres|t' ]]
    dir="$(mktemp -d)"
    holder= contender=
    cleanup() {
        exec 8>&-
        for p in "$holder" "$contender"; do
            if [[ -n "$p" ]]; then kill "$p" 2>/dev/null || true; wait "$p" 2>/dev/null || true; fi
        done
        rm -rf -- "$dir"
    }
    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    mkfifo "$dir/holder.in"
    exec 8<>"$dir/holder.in"

    client -d "$db" -f qa/faq-ledger/race-setup.sql
    (exec_client -d "$db") <"$dir/holder.in" >"$dir/holder.out" 2>&1 8>&- &
    holder=$!
    cat qa/faq-ledger/race-holder.sql >&8
    held=false
    for _ in {1..80}; do
        if grep -qx VOXERA_FIXTURE_LOCK_HELD "$dir/holder.out"; then held=true; break; fi
        kill -0 "$holder" 2>/dev/null || break
        sleep .1
    done
    if [[ "$held" != true ]]; then cat "$dir/holder.out"; exit 1; fi
    (exec_client -d "$db" -f qa/faq-ledger/race-contender.sql) >"$dir/contender.out" 2>&1 8>&- &
    contender=$!
    observed=false
    for _ in {1..80}; do
        if [[ "$(client -d "$db" -At -c "
            SELECT EXISTS (
                SELECT FROM pg_stat_activity waiter
                JOIN pg_stat_activity blocker ON blocker.pid = ANY(pg_blocking_pids(waiter.pid))
                WHERE waiter.datname = current_database() AND blocker.datname = current_database()
                  AND waiter.application_name = 'voxera_faq_fixture_contender'
                  AND blocker.application_name = 'voxera_faq_fixture_holder'
                  AND waiter.wait_event_type = 'Lock'
            )")" == t ]]; then observed=true; break; fi
        kill -0 "$contender" 2>/dev/null || break
        sleep .1
    done
    if [[ "$observed" != true ]]; then
        cat "$dir/holder.out" "$dir/contender.out"
        echo 'No blocker relationship observed' >&2
        exit 1
    fi
    printf 'COMMIT;\n\\q\n' >&8
    exec 8>&-
    if ! wait "$holder"; then cat "$dir/holder.out"; exit 1; fi
    holder=
    if ! wait "$contender"; then cat "$dir/contender.out"; exit 1; fi
    contender=
    client -d "$db" -f qa/faq-ledger/race-assert.sql
)

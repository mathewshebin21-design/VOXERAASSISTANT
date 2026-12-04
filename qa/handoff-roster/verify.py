"""A synthetic authority row and reservation, never a dispatch or real caller."""
import os
import time
from concurrent.futures import ThreadPoolExecutor
from queue import Queue

import psycopg

if os.environ.get("FIXTURE_SCOPE") != "disposable-actions":
    raise SystemExit("Fixture scope missing. No connection opened.")

PORT = int(os.environ["SIDECAR_PORT"])
SCHEMA = "voice_roster_fixture"
TENANT = "fictional-a"
OTHER = "fictional-b"
RECIPIENT = "fixture-recipient"


def session(owner=False):
    who, pw = ("voxera_owner", "owner-dev-only") if owner else ("voxera_app", "app-dev-only")
    return psycopg.connect(host="127.0.0.1", port=PORT, dbname="voxera_test", user=who, password=pw, connect_timeout=4)


def scope(conn, tenant):
    conn.execute("SELECT set_config('fixture.tenant', %s, true)", (tenant,))
    conn.execute("SET LOCAL lock_timeout = '20s'")
    conn.execute("SET LOCAL statement_timeout = '25s'")


def prepare():
    with session(owner=True) as conn:
        assert conn.execute("SELECT current_database(),session_user").fetchone() == ("voxera_test", "voxera_owner")
        assert conn.execute("SELECT to_regnamespace(%s)", (SCHEMA,)).fetchone() == (None,)
        conn.execute(f"CREATE SCHEMA {SCHEMA}")
        conn.execute(f"""
            CREATE TABLE {SCHEMA}.roster (
                tenant text NOT NULL, recipient text NOT NULL, revision integer NOT NULL,
                member boolean NOT NULL, present boolean NOT NULL, route text,
                lease_until timestamptz NOT NULL, PRIMARY KEY (tenant,recipient)
            );
            CREATE TABLE {SCHEMA}.reservation (
                tenant text NOT NULL, logical_call text NOT NULL, recipient text NOT NULL,
                revision integer NOT NULL, PRIMARY KEY (tenant,logical_call)
            );
            GRANT USAGE ON SCHEMA {SCHEMA} TO voxera_app;
            GRANT SELECT, UPDATE (recipient) ON {SCHEMA}.roster TO voxera_app;
            GRANT SELECT, INSERT ON {SCHEMA}.reservation TO voxera_app;
        """)
        for table in ("roster", "reservation"):
            conn.execute(f"ALTER TABLE {SCHEMA}.{table} ENABLE ROW LEVEL SECURITY")
            conn.execute(f"""
                CREATE POLICY scoped ON {SCHEMA}.{table} FOR ALL TO voxera_app
                USING (tenant=current_setting('fixture.tenant',true))
                WITH CHECK (tenant=current_setting('fixture.tenant',true))
            """)
        conn.execute(f"DROP POLICY scoped ON {SCHEMA}.roster")
        # A permissive USING policy is needed for SELECT FOR UPDATE too, but its
        # WITH CHECK prevents an app session from changing even the granted column.
        conn.execute(f"CREATE POLICY visible ON {SCHEMA}.roster FOR SELECT TO voxera_app "
                     "USING (tenant=current_setting('fixture.tenant',true))")
        conn.execute(f"CREATE POLICY lock_only ON {SCHEMA}.roster FOR UPDATE TO voxera_app "
                     "USING (tenant=current_setting('fixture.tenant',true)) WITH CHECK (false)")


def reset(conn, tenant=TENANT):
    conn.execute(f"""
        INSERT INTO {SCHEMA}.roster VALUES (%s,%s,1,true,true,'route-a',clock_timestamp()+interval '1 minute')
        ON CONFLICT (tenant,recipient) DO UPDATE SET revision=1, member=true, present=true,
        route='route-a', lease_until=clock_timestamp()+interval '1 minute'
    """, (tenant, RECIPIENT))
    conn.commit()


def reserve(conn, tenant, logical_call):
    row = conn.execute(f"""
        SELECT revision,member,present,route,lease_until FROM {SCHEMA}.roster
        WHERE tenant=%s AND recipient=%s FOR UPDATE
    """, (tenant, RECIPIENT)).fetchone()
    now = conn.execute("SELECT clock_timestamp()").fetchone()[0]
    if row is None or row[:4] != (1, True, True, "route-a") or row[4] <= now:
        return False
    return conn.execute(f"""
        INSERT INTO {SCHEMA}.reservation VALUES (%s,%s,%s,%s)
        ON CONFLICT (tenant,logical_call) DO NOTHING RETURNING revision
    """, (tenant, logical_call, RECIPIENT, row[0])).fetchone() == (1,)


def await_block(holder, future, pids):
    pid = pids.get(timeout=5)
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        if holder.execute("SELECT %s=ANY(pg_blocking_pids(%s))", (holder.info.backend_pid, pid)).fetchone()[0]:
            return
        if future.done():
            raise AssertionError(f"peer completed before expected lock: {future.result()!r}")
        time.sleep(.020)
    raise AssertionError("database did not report the expected blocker")


def call_check(tenant, logical_call):
    with session() as conn:
        scope(conn, tenant)
        return reserve(conn, TENANT, logical_call)


def revocation_first(kind, assignment):
    call = f"reject-{kind}"
    pids = Queue()

    def contender():
        with session() as conn:
            scope(conn, TENANT)
            pids.put(conn.info.backend_pid)
            return reserve(conn, TENANT, call)

    with ThreadPoolExecutor(max_workers=1) as pool, session(owner=True) as holder:
        reset(holder)
        if kind == "lease":
            # Commit the lease before the row is locked, preserving revision and
            # making expiry, not a revision change, the sole reason for denial.
            holder.execute(f"UPDATE {SCHEMA}.roster SET lease_until=clock_timestamp()+interval '4 seconds' WHERE tenant=%s", (TENANT,))
            holder.commit()
        lease = holder.execute(f"SELECT lease_until FROM {SCHEMA}.roster WHERE tenant=%s FOR UPDATE", (TENANT,)).fetchone()[0]
        if assignment:
            holder.execute(f"UPDATE {SCHEMA}.roster SET {assignment} WHERE tenant=%s", (TENANT,))
        assert kind != "lease" or holder.execute("SELECT clock_timestamp() < %s", (lease,)).fetchone() == (True,)
        peer = pool.submit(contender)
        await_block(holder, peer, pids)
        if kind == "lease":
            # The database must observe the contender already blocked before
            # expiry; this makes a pre-lock clock sample observably wrong.
            assert holder.execute("SELECT clock_timestamp() < %s", (lease,)).fetchone() == (True,)
            holder.execute("SELECT pg_sleep(greatest(0, extract(epoch FROM (%s-clock_timestamp()))))", (lease,))
            assert holder.execute("SELECT clock_timestamp() >= %s", (lease,)).fetchone() == (True,)
        holder.commit()
        assert peer.result(timeout=7) is False
    print(f"Observed authority-first lock: {kind} denied before reservation.", flush=True)


def reservation_first(commit):
    call = "first-commit" if commit else "first-rollback"
    pids = Queue()

    def revoke():
        with session(owner=True) as conn:
            conn.execute("SET LOCAL lock_timeout = '20s'")
            pids.put(conn.info.backend_pid)
            conn.execute(f"UPDATE {SCHEMA}.roster SET revision=2,member=false WHERE tenant=%s", (TENANT,))

    with session(owner=True) as owner:
        reset(owner)
    with ThreadPoolExecutor(max_workers=1) as pool, session() as holder:
        scope(holder, TENANT)
        assert reserve(holder, TENANT, call)
        peer = pool.submit(revoke)
        await_block(holder, peer, pids)
        holder.commit() if commit else holder.rollback()
        peer.result(timeout=7)
    with session() as reader:
        scope(reader, TENANT)
        assert reader.execute(f"SELECT revision FROM {SCHEMA}.reservation WHERE logical_call=%s", (call,)).fetchall() == (
            [(1,)] if commit else [])
        assert reserve(reader, TENANT, "after-"+call) is False
    print(f"Observed reservation-first lock ({'commit' if commit else 'rollback'}); later stale proof denied.", flush=True)


def main():
    prepare()
    try:
        for kind, assignment in (
            ("membership", "revision=2, member=false"),
            ("presence", "revision=2, present=false"),
            ("route", "revision=2, route='route-b'"),
            ("regrant", "revision=3"),
            ("lease", None),
        ):
            revocation_first(kind, assignment)
        reservation_first(True)
        reservation_first(False)
        with session(owner=True) as owner:
            reset(owner)
        assert call_check(OTHER, "cross-tenant") is False
        with session(owner=True) as owner:
            assert owner.execute(f"SELECT logical_call FROM {SCHEMA}.reservation").fetchall() == [("first-commit",)]
        print("Cross-tenant reservation denied; only committed synthetic reservation persisted. No dispatch performed.")
    finally:
        with session(owner=True) as owner:
            owner.execute(f"DROP SCHEMA {SCHEMA} CASCADE")


if __name__ == "__main__":
    main()

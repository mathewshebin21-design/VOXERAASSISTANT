"""Disposable GitHub sidecar only. Test one synthetic budget across two DB sessions."""
import os
import time
from concurrent.futures import ThreadPoolExecutor
from queue import Queue

import psycopg
from psycopg.errors import InsufficientPrivilege

if os.environ.get("FIXTURE_SCOPE") != "disposable-actions":
    raise SystemExit("Fixture scope missing. No connection opened.")

PORT = int(os.environ["SIDECAR_PORT"])
DB = "voxera_test"
TENANT = "fictional-tenant-a"
OTHER = "fictional-tenant-b"
INSERT = """
INSERT INTO voice_budget_fixture.reservations (tenant, logical_call, media_epoch)
VALUES (%s, %s, %s) ON CONFLICT (tenant, logical_call) DO NOTHING RETURNING media_epoch
"""


def session(owner=False):
    user, pw = ("voxera_owner", "owner-dev-only") if owner else ("voxera_app", "app-dev-only")
    return psycopg.connect(host="127.0.0.1", port=PORT, dbname=DB, user=user, password=pw, connect_timeout=4)


def scope(conn, tenant):
    conn.execute("SELECT set_config('fixture.tenant', %s, true)", (tenant,))


def prepare():
    with session(owner=True) as conn:
        assert conn.execute("SELECT current_database(),current_user").fetchone() == (DB, "voxera_owner")
        assert conn.execute("SELECT to_regnamespace('voice_budget_fixture')").fetchone() == (None,)
        conn.execute("CREATE SCHEMA voice_budget_fixture")
        conn.execute("""
        CREATE TABLE voice_budget_fixture.reservations (
            tenant text NOT NULL, logical_call text NOT NULL, media_epoch bigint NOT NULL CHECK (media_epoch >= 0),
            PRIMARY KEY (tenant, logical_call)
        )
        """)
        conn.execute("ALTER TABLE voice_budget_fixture.reservations ENABLE ROW LEVEL SECURITY")
        conn.execute("CREATE POLICY fixture_scope ON voice_budget_fixture.reservations FOR ALL TO voxera_app "
                     "USING (tenant = current_setting('fixture.tenant', true)) "
                     "WITH CHECK (tenant = current_setting('fixture.tenant', true))")
        conn.execute("GRANT USAGE ON SCHEMA voice_budget_fixture TO voxera_app")
        conn.execute("GRANT SELECT, INSERT ON voice_budget_fixture.reservations TO voxera_app")


def race(*, call, commit):
    peer_pid = Queue()

    def contender():
        with session() as conn:
            scope(conn, TENANT)
            conn.execute("SET LOCAL lock_timeout = '5s'")
            peer_pid.put(conn.info.backend_pid)
            return conn.execute(INSERT, (TENANT, call, 7)).fetchone()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with session() as holder:
            scope(holder, TENANT)
            assert holder.execute(INSERT, (TENANT, call, 2)).fetchone() == (2,)
            peer = pool.submit(contender)
            pid = peer_pid.get(timeout=4)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if holder.execute("SELECT %s = ANY(pg_blocking_pids(%s))", (holder.info.backend_pid, pid)).fetchone()[0]:
                    break
                if peer.done():
                    raise AssertionError("contender unexpectedly finished before holder resolved")
                time.sleep(.015)
            else:
                raise AssertionError("no actual DB lock relationship seen")
            if commit:
                holder.commit()
            else:
                holder.rollback()
            assert peer.result(timeout=6) == (None if commit else (7,))
    with session() as third:
        scope(third, TENANT)
        assert third.execute(INSERT, (TENANT, call, 19)).fetchone() is None
        assert third.execute(
            "SELECT media_epoch FROM voice_budget_fixture.reservations WHERE logical_call = %s", (call,)
        ).fetchall() == [(2 if commit else 7,)]


def rls():
    with session() as conn:
        assert conn.execute("SELECT rolbypassrls, rolsuper FROM pg_roles WHERE rolname=current_user").fetchone() == (False, False)
        assert conn.execute("SELECT count(*) FROM voice_budget_fixture.reservations").fetchone() == (0,)
        scope(conn, OTHER)
        assert conn.execute("SELECT count(*) FROM voice_budget_fixture.reservations").fetchone() == (0,)
        assert conn.execute(INSERT, (OTHER, "fixture-commit", 11)).fetchone() == (11,)
        try:
            with conn.transaction():
                conn.execute(INSERT, (TENANT, "foreign-write", 0))
            raise AssertionError("foreign write accepted")
        except InsufficientPrivilege:
            pass
    with session(owner=True) as conn:
        assert conn.execute("SELECT count(*) FROM voice_budget_fixture.reservations").fetchone() == (3,)
        conn.execute("DROP SCHEMA voice_budget_fixture CASCADE")


if __name__ == "__main__":
    prepare()
    race(call="fixture-commit", commit=True)
    race(call="fixture-rollback", commit=False)
    rls()
    print("Observed actual cross-session blocking, exact one attempt after commit or rollback, reconnect denial and RLS.")

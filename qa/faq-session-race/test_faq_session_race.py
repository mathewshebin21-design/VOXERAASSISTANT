"""Disposable QA: real /logout API vs one scoped synthetic receipt."""

import time
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event
from uuid import UUID

import pytest
from app.db import engine as api_engine
from app.security import decode_access_token
from sqlalchemy import event, text
from tests.conftest import join

PATH = "/v1/auth/logout"
CREATION = """
CREATE TABLE public.faq_session_race_receipts (
  organization_id uuid NOT NULL REFERENCES public.organizations ON DELETE CASCADE,
  session_id uuid NOT NULL REFERENCES public.auth_sessions ON DELETE CASCADE,
  PRIMARY KEY (organization_id,session_id)
)
"""
RLS = """
CREATE POLICY faq_session_fixture_scope ON public.faq_session_race_receipts FOR ALL TO voxera_app
USING (organization_id::text=current_setting('app.org_id',true))
WITH CHECK (organization_id::text=current_setting('app.org_id',true))
"""


@pytest.fixture
def fixture_table(owner_engine):
    with owner_engine.begin() as conn:
        assert conn.execute(text("SELECT to_regclass('public.faq_session_race_receipts')")).scalar_one() is None
        conn.execute(text(CREATION))
        conn.execute(text("ALTER TABLE public.faq_session_race_receipts ENABLE ROW LEVEL SECURITY"))
        conn.execute(text(RLS))
        conn.execute(text("GRANT SELECT, INSERT ON public.faq_session_race_receipts TO voxera_app"))
    yield
    with owner_engine.begin() as conn:
        conn.execute(text("DROP TABLE public.faq_session_race_receipts"))


def runtime(conn, tenant, actor):
    assert conn.execute(
        text("""
     SELECT session_user,current_user,current_setting('transaction_isolation'),rolsuper,rolbypassrls
     FROM pg_roles WHERE rolname=current_user
    """)
    ).one() == ("voxera_app", "voxera_app", "read committed", False, False)
    conn.execute(text("SET LOCAL lock_timeout='15s'"))
    conn.execute(text("SET LOCAL statement_timeout='18s'"))
    conn.execute(
        text("SELECT set_config('app.org_id',:tenant,true),set_config('app.user_id',:actor,true)"),
        {"tenant": str(tenant), "actor": str(actor)},
    )


def attached_membership(conn, org, uid):
    return conn.execute(
        text("SELECT id FROM memberships WHERE organization_id=:org AND user_id=:actor AND role='admin'"),
        {"org": org, "actor": uid},
    ).scalar_one_or_none()


def still_current(conn, sid, uid):
    # FOR KEY SHARE would not serialize with this non-key logout update.
    state = conn.execute(
        text("SELECT revoked_at,expires_at FROM auth_sessions WHERE id=:sid AND user_id=:uid FOR SHARE"),
        {"sid": sid, "uid": uid},
    ).one_or_none()
    now = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
    return state is not None and state.revoked_at is None and state.expires_at > now


def store_fixture_receipt(conn, org, sid):
    conn.execute(
        text("INSERT INTO public.faq_session_race_receipts (organization_id,session_id) VALUES (:org,:sid)"),
        {"org": org, "sid": sid},
    )


def await_block(observer, *, holder, loser):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        if observer.execute(
            text("SELECT :holder=ANY(pg_blocking_pids(:loser))"), {"holder": holder, "loser": loser}
        ).scalar_one():
            return
        time.sleep(0.015)
    pytest.fail("PostgreSQL did not report the expected blocking backend")


@pytest.mark.parametrize("winner", ["logout", "approval"])
def test_actual_logout_serializes_with_fixture_approval(winner, make_account, app_engine, fixture_table):
    proposer = make_account(f"race-owner-{winner}@e2e.example")
    reviewer = make_account(f"race-reviewer-{winner}@e2e.example")
    join(proposer, reviewer, "admin")
    org, uid = UUID(proposer.org_id), UUID(reviewer.user_id)
    sid = UUID(decode_access_token(reviewer.tokens["access_token"])["sid"])
    logout_pid, approval_pid = Queue(), Queue()
    written, release = Event(), Event()

    def is_logout_update(statement):
        return "update auth_sessions set revoked_at" in " ".join(statement.lower().split())

    def before(conn, _cursor, statement, _parameters, _ctx, _many):
        if is_logout_update(statement):
            logout_pid.put(conn.connection.driver_connection.info.backend_pid)

    def after(_conn, _cursor, statement, _parameters, _ctx, _many):
        if winner == "logout" and is_logout_update(statement):
            written.set()
            assert release.wait(timeout=12), "fixture did not release the held logout transaction"

    def approve():
        with app_engine.begin() as conn:
            runtime(conn, org, uid)
            assert attached_membership(conn, org, uid) is not None  # existing authenticated UI admission
            approval_pid.put(conn.execute(text("SELECT pg_backend_pid()")).scalar_one())
            if not still_current(conn, sid, uid):
                return False
            store_fixture_receipt(conn, org, sid)
            return True

    event.listen(api_engine, "before_cursor_execute", before)
    event.listen(api_engine, "after_cursor_execute", after)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool, app_engine.connect() as observer:
            if winner == "logout":
                logout = pool.submit(reviewer.post, PATH, json={})
                try:
                    assert written.wait(timeout=8), "real logout did not reach its write"
                    pid = logout_pid.get(timeout=4)
                    candidate = pool.submit(approve)
                    reader_pid = approval_pid.get(timeout=4)
                    await_block(observer, holder=pid, loser=reader_pid)
                finally:
                    release.set()
                assert logout.result(timeout=8).status_code == 204
                assert candidate.result(timeout=8) is False
            else:
                with app_engine.begin() as conn:
                    runtime(conn, org, uid)
                    assert attached_membership(conn, org, uid) is not None
                    assert still_current(conn, sid, uid)
                    pid = conn.execute(text("SELECT pg_backend_pid()")).scalar_one()
                    logout = pool.submit(reviewer.post, PATH, json={})
                    await_block(observer, holder=pid, loser=logout_pid.get(timeout=5))
                    store_fixture_receipt(conn, org, sid)
                assert logout.result(timeout=8).status_code == 204
    finally:
        release.set()
        event.remove(api_engine, "before_cursor_execute", before)
        event.remove(api_engine, "after_cursor_execute", after)

    # Different connection: see the actual commit state, not tentative results.
    with app_engine.begin() as conn:
        runtime(conn, org, uid)
        assert not still_current(conn, sid, uid)
        n = conn.execute(text("SELECT count(*) FROM public.faq_session_race_receipts")).scalar_one()
        assert n == int(winner == "approval")
    assert reviewer.get("/v1/me").status_code == 401

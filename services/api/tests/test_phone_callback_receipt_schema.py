"""Schema-only acceptance on the disposable PostgreSQL test database.

Concurrent confirmations, idempotent success replay, and deletion racing a
confirmation require a future atomic writer. This suite does not prove them.
"""

import uuid
from importlib import import_module

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError


def _set_tenant(conn, org_id):
    conn.execute(text("SELECT set_config('app.org_id', :org, true)"), {"org": org_id})


def _insert(conn, org_id, call_id, case_id, *, proof=b"\x01" * 32, key_version=1):
    return conn.execute(
        text(
            "INSERT INTO phone_callback_receipts "
            "(organization_id, call_id, case_id, proof_hmac, digest_key_version) "
            "VALUES (:org, :call, :case, :proof, :version)"
        ),
        {"org": org_id, "call": call_id, "case": case_id, "proof": proof, "version": key_version},
    )


def _expect_sqlstate(conn, code, sql_fn):
    with pytest.raises(DBAPIError) as exc, conn.begin_nested():
        sql_fn()
    assert exc.value.orig.sqlstate == code


def _seed_call(conn, org_id, call_id):
    conn.execute(
        text(
            "INSERT INTO calls (id, organization_id, channel, status, ai_disclosure_played,"
            " recording_notice_played, transcript_retained) "
            "VALUES (:id, :org, 'phone', 'in_progress', true, true, false)"
        ),
        {"id": call_id, "org": org_id},
    )


@pytest.fixture
def callback_records(make_account, owner_engine):
    a = make_account("callback-schema-a@example.com")
    b = make_account("callback-schema-b@example.com")
    records = [(account.org_id, uuid.uuid4(), uuid.uuid4()) for account in (a, b)]
    with owner_engine.begin() as conn:
        for org_id, call_id, case_id in records:
            _seed_call(conn, org_id, call_id)
            conn.execute(
                text(
                    "INSERT INTO caller_messages (id, organization_id, kind, summary, urgent, status, source) "
                    "VALUES (:id, :org, 'callback', 'Fictional fixture', false, 'new', 'voice_worker')"
                ),
                {"id": case_id, "org": org_id},
            )
    yield records
    with owner_engine.begin() as conn:
        for _, call_id, _ in records:
            # Clear our own receipts, even if a failed test leaves rows behind.
            conn.execute(text("DELETE FROM calls WHERE id = :id"), {"id": call_id})


def test_receipt_is_tenant_scoped_and_append_only(callback_records, app_engine):
    (org_id, call_id, case_id), (other_org, other_call, other_case) = callback_records
    with app_engine.begin() as conn:
        _set_tenant(conn, org_id)
        _expect_sqlstate(conn, "42501", lambda: _insert(conn, other_org, other_call, other_case))
        _expect_sqlstate(conn, "23503", lambda: _insert(conn, org_id, other_call, case_id))
        _expect_sqlstate(conn, "23503", lambda: _insert(conn, org_id, call_id, other_case))
        _expect_sqlstate(conn, "42501", lambda: _insert(conn, org_id, call_id, None, proof=None, key_version=None))
        _expect_sqlstate(conn, "23514", lambda: _insert(conn, org_id, call_id, case_id, proof=b"short"))
        _expect_sqlstate(conn, "23514", lambda: _insert(conn, org_id, call_id, case_id, key_version=0))
        _insert(conn, org_id, call_id, case_id)
        _expect_sqlstate(conn, "23505", lambda: _insert(conn, org_id, call_id, case_id))
        assert conn.execute(text("SELECT case_id FROM phone_callback_receipts")).scalar_one() == case_id
        _expect_sqlstate(
            conn, "42501", lambda: conn.execute(text("UPDATE phone_callback_receipts SET proof_hmac = NULL"))
        )
        _expect_sqlstate(conn, "42501", lambda: conn.execute(text("DELETE FROM phone_callback_receipts")))
        _expect_sqlstate(conn, "42501", lambda: conn.execute(text("TRUNCATE phone_callback_receipts")))
        _expect_sqlstate(
            conn,
            "42501",
            lambda: conn.execute(
                text(
                    "INSERT INTO phone_callback_receipts "
                    "(organization_id, call_id, case_id, proof_hmac, digest_key_version, recorded_at) "
                    "VALUES (:org, :call, :case, :proof, 1, now())"
                ),
                {"org": org_id, "call": call_id, "case": case_id, "proof": b"\x01" * 32},
            ),
        )
        _set_tenant(conn, other_org)
        assert conn.execute(text("SELECT count(*) FROM phone_callback_receipts")).scalar_one() == 0
        _set_tenant(conn, "")
        assert conn.execute(text("SELECT count(*) FROM phone_callback_receipts")).scalar_one() == 0


def test_runtime_parent_deletion_scrubs_only_its_own_receipt(callback_records, app_engine, owner_engine):
    (org_id, call_id, case_id), (other_org, other_call, other_case) = callback_records
    with app_engine.begin() as conn:
        _set_tenant(conn, other_org)
        _insert(conn, other_org, other_call, other_case)

    with app_engine.begin() as conn:
        _set_tenant(conn, org_id)
        _insert(conn, org_id, call_id, case_id)
        assert conn.execute(text("DELETE FROM caller_messages WHERE id = :id"), {"id": other_case}).rowcount == 0
        assert conn.execute(text("DELETE FROM calls WHERE id = :id"), {"id": other_call}).rowcount == 0
        assert conn.execute(text("DELETE FROM caller_messages WHERE id = :id"), {"id": case_id}).rowcount == 1
        tombstone = conn.execute(
            text("SELECT call_id, case_id, proof_hmac, digest_key_version FROM phone_callback_receipts")
        ).one()
        assert tombstone == (call_id, None, None, None)

    with owner_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO caller_messages (id, organization_id, kind, summary, urgent, status, source) "
                "VALUES (:id, :org, 'callback', 'Fictional replacement', false, 'new', 'voice_worker')"
            ),
            {"id": case_id, "org": org_id},
        )

    with app_engine.begin() as conn:
        _set_tenant(conn, org_id)
        _expect_sqlstate(conn, "23505", lambda: _insert(conn, org_id, call_id, case_id))
        assert conn.execute(text("DELETE FROM calls WHERE id = :id"), {"id": call_id}).rowcount == 1
        assert conn.execute(text("SELECT count(*) FROM phone_callback_receipts")).scalar_one() == 0
        # The call record lifecycle does not imply erasure of a separate case.
        assert (
            conn.execute(text("SELECT id FROM caller_messages WHERE id = :id"), {"id": case_id}).scalar_one() == case_id
        )
        _set_tenant(conn, other_org)
        assert conn.execute(text("SELECT case_id FROM phone_callback_receipts")).scalar_one() == other_case


def test_same_case_cannot_be_reused_for_a_distinct_call(callback_records, app_engine, owner_engine):
    (org_id, call_id, case_id), _ = callback_records
    distinct_call = uuid.uuid4()
    with owner_engine.begin() as conn:
        _seed_call(conn, org_id, distinct_call)
    with app_engine.begin() as conn:
        _set_tenant(conn, org_id)
        _insert(conn, org_id, call_id, case_id)
        _expect_sqlstate(conn, "23505", lambda: _insert(conn, org_id, distinct_call, case_id))


def test_populated_migration_cannot_downgrade(callback_records, app_engine, owner_engine):
    (org_id, call_id, case_id), _ = callback_records
    with app_engine.begin() as conn:
        _set_tenant(conn, org_id)
        _insert(conn, org_id, call_id, case_id)
    migration = import_module("migrations.versions.0017_phone_callback_receipts")
    with owner_engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            _expect_sqlstate(conn, "P0001", migration.downgrade)
        assert conn.execute(text("SELECT count(*) FROM phone_callback_receipts")).scalar_one() == 1

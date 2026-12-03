"""Schema-only fictional cases for disposable PostgreSQL, never a hosted DB.

These tests do not establish media authenticity, verifier/writer call ordering,
physical hangup races, or durable verification-plus-consumption integration.
"""

import uuid
from importlib import import_module

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError


@pytest.fixture
def callback_calls(make_account, owner_engine):
    calls = [(make_account(f"challenge-schema-{i}@example.com").org_id, uuid.uuid4(), uuid.uuid4()) for i in (1, 2)]
    with owner_engine.begin() as conn:
        for org, call, case in calls:
            conn.execute(
                text(
                    "INSERT INTO calls (id, organization_id, channel, status, ai_disclosure_played,"
                    " recording_notice_played, transcript_retained) "
                    "VALUES (:call, :org, 'phone', 'in_progress', true, true, false)"
                ),
                {"org": org, "call": call},
            )
            conn.execute(
                text(
                    "INSERT INTO caller_messages (id, organization_id, kind, summary, urgent, status, source) "
                    "VALUES (:case, :org, 'callback', 'Fictional schema fixture', false, 'new', 'phone_callback')"
                ),
                {"org": org, "case": case},
            )
    yield calls
    with owner_engine.begin() as conn:
        for _, call, _ in calls:
            conn.execute(text("DELETE FROM calls WHERE id = :call"), {"call": call})


def _scope(conn, org):
    conn.execute(text("SELECT set_config('app.org_id', :org, true)"), {"org": org})


def _expect(conn, sqlstate, action):
    with pytest.raises(DBAPIError) as exc, conn.begin_nested():
        action()
    assert exc.value.orig.sqlstate == sqlstate


def _arm(conn, org, call, *, seconds=60, media_end=1000, digest=b"d" * 32, media_clock_id=None):
    challenge, prompt = uuid.uuid4(), uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO phone_callback_challenges "
            "(organization_id, call_id, challenge_id, prompt_attempt_id, draft_id, draft_version,"
            " expires_at, media_clock_id, armed_media_sequence, armed_media_at_ms, media_expires_at_ms,"
            " draft_hmac, media_binding_hmac, digest_key_version) "
            "VALUES (:org, :call, :challenge, :prompt, :draft, 1,"
            " clock_timestamp() + make_interval(secs => :seconds), :clock, 10, 100, :media_end, :hmac, :media, 1)"
        ),
        {
            "org": org,
            "call": call,
            "challenge": challenge,
            "prompt": prompt,
            "draft": uuid.uuid4(),
            "seconds": seconds,
            "clock": uuid.uuid4() if media_clock_id is None else media_clock_id,
            "media_end": media_end,
            "hmac": digest,
            "media": b"m" * 32,
        },
    )
    return challenge, prompt


def test_isolation_single_current_challenge_and_least_privilege(callback_calls, app_engine):
    (org, call, _), (other_org, other_call, _) = callback_calls
    with app_engine.begin() as conn:
        _scope(conn, org)
        _expect(conn, "42501", lambda: _arm(conn, other_org, other_call))
        _expect(conn, "23503", lambda: _arm(conn, org, other_call))
        _arm(conn, org, call)
        _expect(conn, "23505", lambda: _arm(conn, org, call))
        for statement in (
            "DELETE FROM phone_callback_challenges",
            "TRUNCATE phone_callback_challenges",
            "UPDATE phone_callback_challenges SET armed_at = now()",
            "UPDATE phone_callback_challenges SET terminal_at = now()",
            "UPDATE phone_callback_challenges SET organization_id = organization_id",
            "UPDATE phone_callback_challenges SET media_clock_id = media_clock_id",
        ):
            _expect(conn, "42501", lambda statement=statement: conn.execute(text(statement)))
        _scope(conn, other_org)
        assert conn.execute(text("SELECT count(*) FROM phone_callback_challenges")).scalar_one() == 0
        assert conn.execute(text("UPDATE phone_callback_challenges SET status = 'invalidated'")).rowcount == 0


def test_bad_wall_media_window_and_digest_are_rejected(callback_calls, app_engine):
    (org, call, _), _ = callback_calls
    with app_engine.begin() as conn:
        _scope(conn, org)
        for options in (
            {"seconds": 0},
            {"seconds": 121},
            {"media_end": 100},
            {"media_end": 30_101},
            {"media_clock_id": uuid.UUID(int=0)},
            {"digest": b"short"},
        ):
            _expect(conn, "23514", lambda options=options: _arm(conn, org, call, **options))
        assert conn.execute(text("SELECT count(*) FROM phone_callback_challenges")).scalar_one() == 0


def test_supersede_requires_next_generation_and_new_identity_then_consume_scrubs(callback_calls, app_engine):
    (org, call, case), _ = callback_calls
    with app_engine.begin() as conn:
        _scope(conn, org)
        old_id, old_prompt = _arm(conn, org, call)
        _expect(conn, "23514", lambda: conn.execute(text("UPDATE phone_callback_challenges SET generation = 2")))
        _expect(conn, "23514", lambda: conn.execute(text("UPDATE phone_callback_challenges SET status = 'consumed'")))
        new_id, new_prompt = uuid.uuid4(), uuid.uuid4()
        supersede = text(
            "UPDATE phone_callback_challenges SET generation = :generation, challenge_id = :challenge, "
            "prompt_attempt_id = :prompt, expires_at = clock_timestamp() + interval '60 seconds', "
            "armed_media_sequence = :seq, armed_media_at_ms = :at"
        )
        args = {"generation": 2, "challenge": new_id, "prompt": new_prompt, "seq": 11, "at": 101}
        _expect(
            conn,
            "23514",
            lambda: conn.execute(supersede, {**args, "generation": 3}),
        )
        _expect(
            conn,
            "23514",
            lambda: conn.execute(supersede, {**args, "prompt": old_prompt}),
        )
        for stale in ({"seq": 9}, {"seq": 10}, {"at": 99}, {"at": 100}):
            _expect(conn, "23514", lambda stale=stale: conn.execute(supersede, {**args, **stale}))
        conn.execute(supersede, args)
        assert old_id != new_id
        assert conn.execute(text("SELECT generation, challenge_id FROM phone_callback_challenges")).one() == (2, new_id)
        conn.execute(
            text(
                "INSERT INTO phone_callback_receipts (organization_id, call_id, case_id, proof_hmac, digest_key_version) "
                "VALUES (:org, :call, :case, :proof, 1)"
            ),
            {"org": org, "call": call, "case": case, "proof": b"r" * 32},
        )
        conn.execute(text("UPDATE phone_callback_challenges SET status = 'consumed'"))
        assert conn.execute(
            text(
                "SELECT status, terminal_at IS NOT NULL, draft_hmac, media_binding_hmac, digest_key_version "
                "FROM phone_callback_challenges"
            )
        ).one() == ("consumed", True, None, None, None)
        _expect(conn, "23514", lambda: conn.execute(text("UPDATE phone_callback_challenges SET status = 'armed'")))


def test_invalidate_scrubs_and_parent_delete_cascades_without_challenge_delete_grant(callback_calls, app_engine):
    (org, call, _), _ = callback_calls
    with app_engine.begin() as conn:
        _scope(conn, org)
        _arm(conn, org, call)
        conn.execute(text("UPDATE phone_callback_challenges SET status = 'invalidated'"))
        assert conn.execute(
            text("SELECT status, draft_hmac, media_binding_hmac, digest_key_version FROM phone_callback_challenges")
        ).one() == ("invalidated", None, None, None)
        assert conn.execute(text("DELETE FROM calls WHERE id = :call"), {"call": call}).rowcount == 1
        assert conn.execute(text("SELECT count(*) FROM phone_callback_challenges")).scalar_one() == 0


def test_populated_challenge_migration_cannot_downgrade(callback_calls, app_engine, owner_engine):
    (org, call, _), _ = callback_calls
    with app_engine.begin() as conn:
        _scope(conn, org)
        _arm(conn, org, call)
    migration = import_module("migrations.versions.0018_phone_callback_challenges")
    with owner_engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            _expect(conn, "P0001", migration.downgrade)
        assert conn.execute(text("SELECT count(*) FROM phone_callback_challenges")).scalar_one() == 1

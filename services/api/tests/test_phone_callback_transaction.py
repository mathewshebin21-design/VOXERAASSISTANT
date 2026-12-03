"""Fictional atomic callback fixtures. Run only on disposable PostgreSQL."""

import hmac
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from queue import Queue

import pytest
from sqlalchemy import create_engine, text

from app.voice.phone_callback_attestation import (
    CallbackBinding,
    CallbackEnvelope,
    CallbackPayload,
    ExpectedCallback,
    ReceiptKey,
    _attestation_bytes,
)
from app.voice.phone_callback_transaction import (
    CallbackTransactionRejected,
    ChallengeKey,
    _challenge_commitments,
    _micros,
    persist_attested_callback,
)

ADAPTER_KEY = b"a" * 32
CHALLENGE_KEY = ChallengeKey(3, b"c" * 32)
RECEIPT_KEY = ReceiptKey(4, b"r" * 32)


def _signed(envelope):
    return replace(envelope, signature=hmac.digest(ADAPTER_KEY, _attestation_bytes(envelope), "sha256"))


@pytest.fixture
def redacted_engine(app_engine):
    engine = create_engine(app_engine.url, hide_parameters=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def armed_callback(make_account, owner_engine, redacted_engine):
    b = CallbackBinding(
        organization_id=uuid.UUID(make_account("callback-transaction@example.com").org_id),
        call_id=uuid.uuid4(),
        call_ref="room-fictional-transaction",
        adapter_id="fictional-adapter",
        challenge_id=str(uuid.uuid4()),
        challenge_generation=1,
        prompt_attempt_id=str(uuid.uuid4()),
        prompt_version=1,
        media_session_id="fictional-session",
        media_clock_id=str(uuid.uuid4()),
        participant_id="fictional-participant",
        draft_id=str(uuid.uuid4()),
        draft_version=1,
    )
    p = CallbackPayload("Fictional Caller", "+447700900123", "Fictional enquiry")
    with owner_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO calls (id, organization_id, channel, status, external_ref,"
                " ai_disclosure_played, recording_notice_played, transcript_retained) "
                "VALUES (:call, :org, 'phone', 'in_progress', :ref, true, true, false)"
            ),
            {"org": b.organization_id, "call": b.call_id, "ref": b.call_ref},
        )
    with redacted_engine.begin() as conn:
        _scope(conn, b.organization_id)
        expires = conn.execute(text("SELECT clock_timestamp()")).scalar_one() + timedelta(seconds=60)
        snapshot = ExpectedCallback(
            binding=b,
            payload=p,
            auth_key_version=2,
            challenge_issued_at_ms=0,  # Database independently generates this timestamp at INSERT.
            challenge_expires_at_ms=_micros(expires) // 1000,
            armed_media_sequence=10,
            armed_media_at_ms=100,
            media_expires_at_ms=1000,
            enabled=True,
        )
        draft, media = _challenge_commitments(snapshot, CHALLENGE_KEY)
        armed = conn.execute(
            text(
                "INSERT INTO phone_callback_challenges "
                "(organization_id, call_id, challenge_id, prompt_attempt_id, draft_id, draft_version, "
                "expires_at, media_clock_id, armed_media_sequence, armed_media_at_ms, media_expires_at_ms, "
                "draft_hmac, media_binding_hmac, digest_key_version) "
                "VALUES (:org, :call, :challenge, :prompt, :draft, 1, :expires, :clock, 10, 100, 1000, "
                ":draft_hmac, :media_hmac, :version) RETURNING armed_at"
            ),
            {
                "org": b.organization_id,
                "call": b.call_id,
                "challenge": uuid.UUID(b.challenge_id),
                "prompt": uuid.UUID(b.prompt_attempt_id),
                "draft": uuid.UUID(b.draft_id),
                "clock": uuid.UUID(b.media_clock_id),
                "expires": expires,
                "draft_hmac": draft,
                "media_hmac": media,
                "version": CHALLENGE_KEY.version,
            },
        ).scalar_one()
    expected = replace(snapshot, challenge_issued_at_ms=(_micros(armed) + 999) // 1000)
    envelope = CallbackEnvelope(
        version=1,
        method="post_playout_dtmf_v1",
        binding=b,
        payload=p,
        auth_key_version=2,
        issued_at_ms=expected.challenge_issued_at_ms,
        expires_at_ms=expected.challenge_expires_at_ms,
        playout_event_id="playout-fixture",
        playout_sequence=12,
        playout_at_ms=150,
        playout_completed=True,
        playout_interrupted=False,
        digit_event_id="digit-fixture",
        digit_sequence=13,
        digit_at_ms=200,
        digit="1",
        participant_connected=True,
        signature=b"",
    )
    yield expected, envelope
    with owner_engine.begin() as conn:
        conn.execute(text("DELETE FROM calls WHERE id = :call"), {"call": b.call_id})


def _scope(conn, organization_id):
    conn.execute(text("SELECT set_config('app.org_id', :org, true)"), {"org": str(organization_id)})


def _persist(conn, expected, envelope):
    return persist_attested_callback(
        conn,
        expected,
        _signed(envelope),
        challenge_key=CHALLENGE_KEY,
        adapter_key=ADAPTER_KEY,
        receipt_key=RECEIPT_KEY,
    )


def _assert_state(conn, count, status):
    assert conn.execute(text("SELECT count(*) FROM caller_messages")).scalar_one() == count
    assert conn.execute(text("SELECT count(*) FROM phone_callback_receipts")).scalar_one() == count
    assert conn.execute(text("SELECT count(*) FROM staff_notification_outbox")).scalar_one() == 0
    assert conn.execute(text("SELECT status FROM phone_callback_challenges")).scalar_one() == status


def _other_attempt(engine, expected, envelope, pids):
    with engine.begin() as conn:
        _scope(conn, expected.binding.organization_id)
        conn.execute(text("SET LOCAL lock_timeout = '15s'"))
        pids.put(conn.execute(text("SELECT pg_backend_pid()")).scalar_one())
        return _persist(conn, expected, envelope)


def _wait_for_blocked_attempt(holder, worker_pid):
    holder_pid = holder.execute(text("SELECT pg_backend_pid()")).scalar_one()
    assert holder_pid != worker_pid
    until = time.monotonic() + 5
    while time.monotonic() < until:
        if holder.execute(
            text("SELECT :holder = ANY(pg_catalog.pg_blocking_pids(:worker))"),
            {"holder": holder_pid, "worker": worker_pid},
        ).scalar_one():
            return
        time.sleep(0.01)
    pytest.fail("The independent callback transaction did not block on the intended holder")


def test_atomic_case_receipt_and_consumption_without_outbox(armed_callback, redacted_engine):
    expected, envelope = armed_callback
    with redacted_engine.begin() as conn:
        _scope(conn, expected.binding.organization_id)
        case = _persist(conn, expected, envelope)
        assert case.created
        _assert_state(conn, 1, "consumed")
        assert conn.execute(
            text("SELECT draft_hmac, media_binding_hmac, digest_key_version FROM phone_callback_challenges")
        ).one() == (None, None, None)
    with redacted_engine.begin() as conn:
        _scope(conn, expected.binding.organization_id)
        with pytest.raises(CallbackTransactionRejected):
            _persist(conn, expected, envelope)
        _assert_state(conn, 1, "consumed")


def test_rejects_actual_owner_even_on_parameter_redacted_engine(armed_callback, owner_engine, monkeypatch):
    from app.voice import phone_callback_transaction as transaction

    expected, envelope = armed_callback
    engine = create_engine(owner_engine.url, hide_parameters=True)

    def never_reach_write(*_args, **_kwargs):
        pytest.fail("An owner connection reached the callback persistence path")

    monkeypatch.setattr(transaction, "_persist", never_reach_write)
    try:
        with engine.begin() as conn:
            _scope(conn, expected.binding.organization_id)
            with pytest.raises(CallbackTransactionRejected):
                _persist(conn, expected, envelope)
            _assert_state(conn, 0, "armed")
    finally:
        engine.dispose()


def test_successful_inner_savepoint_is_still_reverted_by_outer_rollback(armed_callback, redacted_engine):
    expected, envelope = armed_callback
    with redacted_engine.connect() as conn:
        tx = conn.begin()
        _scope(conn, expected.binding.organization_id)
        assert _persist(conn, expected, envelope).created
        _assert_state(conn, 1, "consumed")
        tx.rollback()
    with redacted_engine.begin() as conn:
        _scope(conn, expected.binding.organization_id)
        _assert_state(conn, 0, "armed")


def test_envelope_expires_while_waiting_on_independent_challenge_lock(armed_callback, redacted_engine):
    expected, envelope = armed_callback
    pids = Queue(maxsize=1)
    with ThreadPoolExecutor(max_workers=1) as executor:
        with redacted_engine.begin() as holder:
            _scope(holder, expected.binding.organization_id)
            holder.execute(text("SELECT challenge_id FROM phone_callback_challenges FOR UPDATE")).scalar_one()
            deadline = holder.execute(text("SELECT clock_timestamp() + interval '8 seconds'")).scalar_one()
            valid_until = _micros(deadline) // 1000
            assert valid_until < envelope.expires_at_ms
            attempted = executor.submit(
                _other_attempt, redacted_engine, expected, replace(envelope, expires_at_ms=valid_until), pids
            )
            _wait_for_blocked_attempt(holder, pids.get(timeout=5))
            # Positive control: the independent transaction hit the lock while
            # still eligible, then the database clock crossed the proof deadline.
            assert holder.execute(
                text("SELECT clock_timestamp() < :deadline"), {"deadline": deadline - timedelta(milliseconds=1)}
            ).scalar_one()
            holder.execute(
                text("SELECT pg_sleep(greatest(0, extract(epoch from (:deadline - clock_timestamp())) + 0.050))"),
                {"deadline": deadline},
            )
        with pytest.raises(CallbackTransactionRejected):
            attempted.result(timeout=7)
    with redacted_engine.begin() as conn:
        _scope(conn, expected.binding.organization_id)
        _assert_state(conn, 0, "armed")


def test_concurrent_confirmation_waits_then_refuses_duplicate(armed_callback, redacted_engine):
    expected, envelope = armed_callback
    pids = Queue(maxsize=1)
    with ThreadPoolExecutor(max_workers=1) as executor:
        with redacted_engine.begin() as holder:
            _scope(holder, expected.binding.organization_id)
            assert _persist(holder, expected, envelope).created
            attempted = executor.submit(_other_attempt, redacted_engine, expected, envelope, pids)
            _wait_for_blocked_attempt(holder, pids.get(timeout=5))
        with pytest.raises(CallbackTransactionRejected):
            attempted.result(timeout=7)
    with redacted_engine.begin() as conn:
        _scope(conn, expected.binding.organization_id)
        _assert_state(conn, 1, "consumed")


def test_rejects_expired_envelope_even_with_valid_mac(armed_callback, redacted_engine):
    expected, envelope = armed_callback
    with redacted_engine.begin() as conn:
        _scope(conn, expected.binding.organization_id)
        expired = replace(
            envelope,
            expires_at_ms=_micros(conn.execute(text("SELECT clock_timestamp()")).scalar_one()) // 1000,
        )
        with pytest.raises(CallbackTransactionRejected):
            _persist(conn, expected, expired)
        _assert_state(conn, 0, "armed")


@pytest.mark.parametrize(
    ("component", "field", "bad"),
    [
        ("binding", "challenge_generation", 2),
        ("binding", "challenge_id", "stale-challenge"),
        ("binding", "participant_id", "other-participant"),
        ("payload", "summary", "Altered fictional draft"),
    ],
)
def test_fresh_valid_mac_for_wrong_expected_context_is_refused(armed_callback, redacted_engine, component, field, bad):
    expected, envelope = armed_callback
    changed = replace(getattr(expected, component), **{field: bad})
    with redacted_engine.begin() as conn:
        _scope(conn, expected.binding.organization_id)
        with pytest.raises(CallbackTransactionRejected):
            _persist(conn, replace(expected, **{component: changed}), replace(envelope, **{component: changed}))
        _assert_state(conn, 0, "armed")


@pytest.mark.parametrize("field", ["challenge_generation", "expires_at_ms"])
def test_failed_consume_rolls_back_created_case_and_receipt(armed_callback, redacted_engine, monkeypatch, field):
    from app.voice import phone_callback_transaction as transaction

    expected, envelope = armed_callback
    consume = transaction._consume

    def fail_at_cas(conn, challenge_id, evidence, case):
        _assert_state(conn, 1, "armed")
        replacement = evidence.challenge_generation + 1 if field == "challenge_generation" else 0
        return consume(conn, challenge_id, replace(evidence, **{field: replacement}), case)

    monkeypatch.setattr(transaction, "_consume", fail_at_cas)
    with redacted_engine.begin() as conn:
        _scope(conn, expected.binding.organization_id)
        with pytest.raises(CallbackTransactionRejected):
            _persist(conn, expected, envelope)
        _assert_state(conn, 0, "armed")

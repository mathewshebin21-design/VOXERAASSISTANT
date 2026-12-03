"""Acceptance for the unwired callback writer using synthetic DB fixtures only."""

import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

import pytest
from sqlalchemy import create_engine, text

from app.voice import phone_callback_storage as callbacks


def _scope(conn, organization_id):
    conn.execute(text("SELECT set_config('app.org_id', :org, true)"), {"org": str(organization_id)})


def _count(conn, table):
    # Internal test-only constants; no external inputs.
    return conn.execute(text(f"SELECT count(*) FROM public.{table}")).scalar_one()


@pytest.fixture
def quiet_app_engine(app_engine):
    engine = create_engine(app_engine.url, hide_parameters=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def proofs(make_account, owner_engine):
    result = [
        callbacks.VerifiedPhoneCallback(
            organization_id=uuid.UUID(make_account(f"callback-writer-{n}@example.com").org_id),
            call_id=uuid.uuid4(),
            call_ref=f"room-callback-fixture-{n}",
            proof_hmac=bytes([n]) * 32,
            digest_key_version=1,
            caller_name="Fictional Caller",
            caller_phone="+447700900123",
            summary="Fictional enquiry",
        )
        for n in (1, 2)
    ]
    with owner_engine.begin() as conn:
        for proof in result:
            conn.execute(
                text(
                    "INSERT INTO calls "
                    "(id, organization_id, channel, status, external_ref, ai_disclosure_played, "
                    "recording_notice_played, transcript_retained) "
                    "VALUES (:call, :org, 'phone', 'in_progress', :ref, true, true, false)"
                ),
                {"call": proof.call_id, "org": proof.organization_id, "ref": proof.call_ref},
            )
    yield result
    with owner_engine.begin() as conn:
        for proof in result:
            # Remove only these fixture calls before the next migration check.
            conn.execute(text("DELETE FROM calls WHERE id = :id"), {"id": proof.call_id})


def test_first_case_is_local_and_exact_replay_after_end_reuses_it(proofs, quiet_app_engine):
    proof, _ = proofs
    with quiet_app_engine.begin() as conn:
        _scope(conn, proof.organization_id)
        first = callbacks.store_phone_callback(conn, proof)
        assert first.created
        assert _count(conn, "caller_messages") == 1
        assert _count(conn, "phone_callback_receipts") == 1
        assert _count(conn, "staff_notification_outbox") == 0
        assert conn.execute(text("SELECT kind, status, source FROM caller_messages")).one() == (
            "callback",
            "new",
            "phone_callback",
        )
        conn.execute(text("UPDATE calls SET status = 'completed', ended_at = now()"))
    with quiet_app_engine.begin() as conn:
        _scope(conn, proof.organization_id)
        assert callbacks.store_phone_callback(conn, proof) == callbacks.StoredCallback(first.case_id, created=False)
        for conflict in (
            replace(proof, proof_hmac=b"x" * 32),
            replace(proof, digest_key_version=2),
            replace(proof, summary="Changed fictional enquiry"),
        ):
            with pytest.raises(callbacks.CallbackConflict):
                callbacks.store_phone_callback(conn, conflict)
        assert _count(conn, "caller_messages") == 1
        assert _count(conn, "staff_notification_outbox") == 0


def test_tombstone_never_recreates_case_for_active_call(proofs, quiet_app_engine):
    proof, _ = proofs
    with quiet_app_engine.begin() as conn:
        _scope(conn, proof.organization_id)
        case = callbacks.store_phone_callback(conn, proof)
        conn.execute(text("DELETE FROM caller_messages WHERE id = :case"), {"case": case.case_id})
    with quiet_app_engine.begin() as conn:
        _scope(conn, proof.organization_id)
        with pytest.raises(callbacks.CallbackConflict):
            callbacks.store_phone_callback(conn, proof)
        assert _count(conn, "caller_messages") == 0
        assert _count(conn, "phone_callback_receipts") == 1
        assert _count(conn, "staff_notification_outbox") == 0


def test_cross_tenant_wrong_binding_notice_and_terminal_call_refused(proofs, quiet_app_engine):
    first, other = proofs
    with quiet_app_engine.begin() as conn:
        _scope(conn, first.organization_id)
        for bad in (
            other,
            replace(first, call_id=other.call_id, call_ref=other.call_ref),
            replace(first, call_ref="room-foreign-reference"),
        ):
            with pytest.raises(callbacks.CallbackNotEligible):
                callbacks.store_phone_callback(conn, bad)
        for column in ("ai_disclosure_played", "recording_notice_played"):
            conn.execute(text(f"UPDATE calls SET {column} = false"))
            with pytest.raises(callbacks.CallbackNotEligible):
                callbacks.store_phone_callback(conn, first)
            conn.execute(text(f"UPDATE calls SET {column} = true"))
        # Termination already committed by the time the new confirmation arrives.
        conn.execute(text("UPDATE calls SET status = 'completed', ended_at = now()"))
    with quiet_app_engine.begin() as conn:
        _scope(conn, first.organization_id)
        with pytest.raises(callbacks.CallbackNotEligible):
            callbacks.store_phone_callback(conn, first)
        assert _count(conn, "caller_messages") == 0
        assert _count(conn, "phone_callback_receipts") == 0


def test_receipt_failure_rolls_back_case_even_if_caller_catches_it(proofs, quiet_app_engine, monkeypatch):
    proof, _ = proofs

    def fail_after_case(conn, *_args):
        assert _count(conn, "caller_messages") == 1
        raise RuntimeError("synthetic fault before receipt")

    with quiet_app_engine.begin() as conn:
        _scope(conn, proof.organization_id)
        with monkeypatch.context() as fault:
            fault.setattr(callbacks, "_insert_receipt", fail_after_case)
            with pytest.raises(RuntimeError, match="synthetic fault"):
                callbacks.store_phone_callback(conn, proof)
        assert _count(conn, "caller_messages") == 0
        assert _count(conn, "phone_callback_receipts") == 0
        assert callbacks.store_phone_callback(conn, proof).created
        assert _count(conn, "caller_messages") == _count(conn, "phone_callback_receipts") == 1
        assert _count(conn, "staff_notification_outbox") == 0


def test_actual_sql_rejection_rolls_back_and_keeps_bound_fields_out_of_engine_logs(
    proofs, owner_engine, quiet_app_engine, caplog
):
    proof, _ = proofs
    with owner_engine.begin() as conn:
        conn.exec_driver_sql(
            "ALTER TABLE phone_callback_receipts ADD CONSTRAINT ck_fixture_receipt_fault CHECK (false) NOT VALID"
        )
    try:
        # SQLAlchemy takes the logging decision at connection checkout.
        with caplog.at_level(logging.INFO, logger="sqlalchemy.engine"), quiet_app_engine.begin() as conn:
            _scope(conn, proof.organization_id)
            with pytest.raises(callbacks.CallbackPersistenceError, match="Callback persistence failed"):
                callbacks.store_phone_callback(conn, proof)
            assert _count(conn, "caller_messages") == 0
            assert _count(conn, "phone_callback_receipts") == 0
            assert "SQL parameters hidden" in caplog.text
            assert not any(part in caplog.text for part in (proof.caller_name, proof.caller_phone, proof.summary))
    finally:
        with owner_engine.begin() as conn:
            conn.exec_driver_sql("ALTER TABLE phone_callback_receipts DROP CONSTRAINT ck_fixture_receipt_fault")


def test_rejects_an_engine_that_could_log_raw_arguments(proofs, app_engine):
    proof, _ = proofs
    assert not app_engine.hide_parameters
    with app_engine.begin() as conn:
        _scope(conn, proof.organization_id)
        with pytest.raises(callbacks.CallbackNotEligible, match="parameter-redacted"):
            callbacks.store_phone_callback(conn, proof)
        assert _count(conn, "caller_messages") == 0


def test_concurrent_exact_confirmation_serializes_to_one_case(proofs, quiet_app_engine):
    proof, _ = proofs
    ready = Event()

    def retry_after_first_transaction_started():
        with quiet_app_engine.begin() as conn:
            _scope(conn, proof.organization_id)
            conn.exec_driver_sql("SET LOCAL lock_timeout = '3s'")
            ready.set()
            return callbacks.store_phone_callback(conn, proof)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with quiet_app_engine.begin() as conn:
            _scope(conn, proof.organization_id)
            first = callbacks.store_phone_callback(conn, proof)
            assert first.created
            contender = pool.submit(retry_after_first_transaction_started)
            assert ready.wait(timeout=3)
        assert contender.result(timeout=4) == callbacks.StoredCallback(first.case_id, created=False)

    with quiet_app_engine.begin() as conn:
        _scope(conn, proof.organization_id)
        assert _count(conn, "caller_messages") == _count(conn, "phone_callback_receipts") == 1
        assert _count(conn, "staff_notification_outbox") == 0

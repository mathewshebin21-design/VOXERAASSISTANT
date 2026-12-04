"""Composed synthetic routing and dormant persistence. Never a live carrier test."""

from dataclasses import replace

import pytest
from sqlalchemy import text

from ._qa_priority_routing import (
    Coverage,
    Next,
    Reason,
    TransferObservation,
    TransferState,
    after_transfer,
    callback_can_attempt_save,
    callback_status,
    choose,
    decide_transfer_outcome,
)
from .test_phone_callback_transaction import (
    _assert_state,
    _persist,
    _scope,
    armed_callback,  # noqa: F401
    redacted_engine,  # noqa: F401
)
from .test_phone_pilot_synthetic_path import (
    _deny_external_http,  # noqa: F401
    make_account,  # noqa: F401
    pilot_accounts,  # noqa: F401
)

COVERAGE = Coverage(
    approved_live_transfer=True,
    scoped_staff_on_duty=True,
    verified_transfer_route=True,
    monitor_fresh=True,
    approved_callback_capture=True,
    accountable_queue_owner=True,
    queue_healthy_and_under_limit=True,
    within_monitored_collection_window=True,
    verified_public_contact=True,
)


@pytest.mark.parametrize(
    "mode, actionable",
    [
        ("routine", False), ("connected", False), ("ambiguous", False),
        ("wrong_recipient", False), ("closed_queue", False),
        ("caller_disconnected", False), ("declined_callback", False),
        ("callback_committed", True), ("callback_rollback", False),
    ],
)
def test_priority_handoff_and_callback_separate_from_actual_connection(
    armed_callback, redacted_engine, pilot_accounts, owner_engine, mode, actionable,  # noqa: F811
):
    expected, envelope = armed_callback
    org = expected.binding.organization_id
    owner = pilot_accounts[org]
    identity = ("fictional-attempt", str(org), str(expected.binding.call_id), "fictional-staff")

    if mode == "routine":
        assert choose(Reason.ROUTINE, COVERAGE, reviewed_ai_action=True) is Next.AI_HANDLE
    else:
        assert choose(Reason.URGENT_BUSINESS, COVERAGE) is Next.OFFER_TRANSFER
        observation = TransferObservation(
            *identity, authenticated_and_current=True, recipient_accepted=False,
            bridge_confirmed=False, caller_connected=True, ended_without_bridge=True,
        )
        if mode == "connected":
            observation = replace(
                observation, recipient_accepted=True, bridge_confirmed=True, ended_without_bridge=False
            )
        elif mode == "ambiguous":
            observation = replace(observation, ended_without_bridge=False)
        elif mode == "wrong_recipient":
            observation = replace(observation, recipient_id="foreign-staff")
        result = decide_transfer_outcome(expected_identity=identity, observed=observation)
        if mode == "connected":
            assert result is TransferState.CONNECTED
        if mode in {"ambiguous", "wrong_recipient"}:
            assert result is TransferState.UNCERTAIN
        presence = mode != "caller_disconnected"
        coverage = replace(
            COVERAGE, scoped_staff_on_duty=False, within_monitored_collection_window=mode != "closed_queue"
        )
        offer = after_transfer(result, coverage, caller_still_present=presence)
        eligible = (
            offer is Next.OFFER_CALLBACK
            and callback_can_attempt_save(
                coverage, explicit_consent=mode != "declined_callback",
                verified_readback=True, caller_still_present=presence,
            )
        )
        assert eligible == (actionable or mode == "callback_rollback")
        if eligible and mode == "callback_rollback":
            with redacted_engine.connect() as conn, conn.begin() as rollback:
                _scope(conn, org)
                assert _persist(conn, expected, envelope).created
                _assert_state(conn, 1, "consumed")
                rollback.rollback()
        elif eligible:
            with redacted_engine.begin() as conn:
                _scope(conn, org)
                stored = _persist(conn, expected, envelope)
                assert stored.created
                _assert_state(conn, 1, "consumed")
            assert owner.get(owner.o(f"/cases/{stored.case_id}")).json()["staff_acknowledged_at"] is None

    with redacted_engine.begin() as conn:
        _scope(conn, org)
        _assert_state(conn, int(actionable), "consumed" if actionable else "armed")
    response = owner.get(owner.o("/cases?status=new"))
    assert response.status_code == 200
    assert len(response.json()) == int(actionable)
    assert ("I saved" in callback_status(durable_save_verified=actionable)) == actionable
    with owner_engine.connect() as conn:
        counts = conn.execute(
            text(
                "SELECT "
                "(SELECT count(*) FROM calls WHERE organization_id = :org), "
                "(SELECT count(*) FROM caller_messages WHERE organization_id = :org AND kind = 'transfer'), "
                "(SELECT count(*) FROM staff_notification_attempts WHERE organization_id = :org), "
                "(SELECT count(*) FROM appointments WHERE organization_id = :org)"
            ),
            {"org": org},
        ).one()
    assert counts == (1, 0, 0, 0)

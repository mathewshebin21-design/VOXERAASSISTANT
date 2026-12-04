"""Test-only adapter: checked fictional receipt -> existing synthetic ingestion."""

import hashlib
import hmac
import json
from datetime import UTC, datetime

import pytest
from app import billing_synthetic_ingestion as ingestion
from app.billing_provenance import TrustedUsageContext, UsageOrigin
from app.billing_quota_storage import create_quota_period
from provenance_fixture import (
    FictionalCallReceipt,
    FictionalSession,
    FixtureRejected,
    signed_fixture_usage,
)
from sqlalchemy import text

_RECEIPT_MAC_VECTOR = b"r" * 32
_INGEST_MAC_VECTOR = b"i" * 32
_AT = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
_NOW = int(_AT.timestamp()) + 1
_MONTH = "2026-12"


class AfterInboxFixtureFault(RuntimeError):
    """Injected only at the existing inbox-to-ledger seam."""


def _mac(raw_body, key):
    return hmac.digest(key, f"{_NOW}.".encode() + raw_body, "sha256").hex()


def _receipt_body(receipt, *, units):
    return json.dumps(
        {
            "receipt_id": receipt.receipt_id,
            "kind": "call_second",
            "units": units,
            "occurred_at": receipt.occurred_at.isoformat(),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def _canonical_ingest_body(accepted):
    return json.dumps(
        {
            "event_id": accepted.event.source_event_id,
            "kind": accepted.event.kind.value,
            "units": accepted.event.units,
            "occurred_at": accepted.occurred_at.isoformat(),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def _from_receipt(conn, session, receipts, raw_receipt):
    accepted = signed_fixture_usage(
        session,
        receipts,
        raw_body=raw_receipt,
        signed_at=_NOW,
        signature=_mac(raw_receipt, _RECEIPT_MAC_VECTOR),
        fixture_key=_RECEIPT_MAC_VECTOR,
        now=_NOW,
    )
    # Construct fresh ingestion bytes from the *validated* receipt result.
    # The incoming receipt bytes/signature are not a billing webhook.
    assert accepted.event.synthetic is True and accepted.event.provider == "fake"
    envelope = _canonical_ingest_body(accepted)
    context = TrustedUsageContext(
        accepted.event.organization_id, accepted.event.provider, UsageOrigin.SYNTHETIC_HARNESS, True
    )
    applied = ingestion.ingest_signed_synthetic_usage(
        conn,
        context=context,
        raw_body=envelope,
        timestamp=_NOW,
        signature_hex=_mac(envelope, _INGEST_MAC_VECTOR),
        shared_secret=_INGEST_MAC_VECTOR,
        now=_NOW,
    )
    return applied, hashlib.sha256(envelope).hexdigest()


def _scope(conn, org):
    conn.execute(text("SELECT set_config('app.org_id', :org, true)"), {"org": str(org)})


def _rows(conn):
    # Deliberately omit tenant WHERE clauses: inspect effective runtime RLS.
    inbox = (
        conn.execute(text("SELECT provider, provider_event_id, payload_sha256, status FROM billing_provider_inbox"))
        .tuples()
        .all()
    )
    usage = (
        conn.execute(
            text("SELECT provider, source_event_id, kind, units, occurred_at, synthetic FROM billing_usage_events")
        )
        .tuples()
        .all()
    )
    return inbox, usage


def _assert_no_settlement(conn):
    assert conn.execute(
        text("SELECT limit_units, consumed_units, reserved_units FROM billing_quota_periods")
    ).one() == (100, 0, 0)
    for statement in (
        "SELECT count(*) FROM billing_quota_reservations",
        "SELECT count(*) FROM live_reservations",
        "SELECT count(*) FROM usage_events",
        "SELECT count(*) FROM billing_subscriptions",
    ):
        assert conn.execute(text(statement)).scalar_one() == 0


def test_checked_receipt_rolls_back_at_ledger_boundary_then_commits_once(make_account, app_engine, monkeypatch):
    uk = make_account("billing-receipt-uk@example.com")
    india = make_account("billing-receipt-in@example.com")
    uk_session = FictionalSession(uk.org_id, "uk-session-fixture", "uk-call-fixture", True)
    in_session = FictionalSession(india.org_id, "in-session-fixture", "in-call-fixture", True)
    receipt = FictionalCallReceipt(
        "call-receipt-ci-001",
        uk.org_id,
        uk_session.session_id,
        uk_session.call_id,
        "simulated",
        "completed",
        37,
        _AT,
    )
    raw = _receipt_body(receipt, units=receipt.units)

    for account in (uk, india):
        with app_engine.begin() as conn:
            _scope(conn, account.org_id)
            assert create_quota_period(conn, organization_id=account.org_id, period_key=_MONTH, limit_units=100)

    with app_engine.begin() as conn:
        _scope(conn, india.org_id)
        with pytest.raises(FixtureRejected):
            _from_receipt(conn, in_session, (receipt,), raw)
        assert _rows(conn) == ([], [])
        _assert_no_settlement(conn)
    with app_engine.begin() as conn:
        _scope(conn, uk.org_id)
        with pytest.raises(FixtureRejected):
            _from_receipt(conn, uk_session, (receipt,), _receipt_body(receipt, units=38))
        assert _rows(conn) == ([], [])

    def fail_after_inbox(conn, event, *, occurred_at):
        inbox, usage = _rows(conn)
        assert len(inbox) == 1 and inbox[0][1] == receipt.receipt_id and inbox[0][3] == "received"
        assert usage == []
        assert event.organization_id == uk.org_id and event.synthetic and event.units == receipt.units
        assert occurred_at == _AT
        raise AfterInboxFixtureFault("fixture ledger insert interrupted")

    # Keep the failed backend checked out when confirming rollback. This
    # forces a different PostgreSQL connection, not just a reused transaction.
    with app_engine.connect() as failed_conn:
        with monkeypatch.context() as fault:
            fault.setattr(ingestion, "record_synthetic_usage", fail_after_inbox)
            with pytest.raises(AfterInboxFixtureFault), failed_conn.begin():
                _scope(failed_conn, uk.org_id)
                failed_pid = failed_conn.execute(text("SELECT pg_backend_pid()")).scalar_one()
                _from_receipt(failed_conn, uk_session, (receipt,), raw)
        with app_engine.begin() as fresh:
            _scope(fresh, uk.org_id)
            assert fresh.execute(text("SELECT pg_backend_pid()")).scalar_one() != failed_pid
            assert _rows(fresh) == ([], [])
            _assert_no_settlement(fresh)

    with app_engine.begin() as conn:
        _scope(conn, uk.org_id)
        applied, digest = _from_receipt(conn, uk_session, (receipt,), raw)
        assert applied is True
    with app_engine.begin() as conn:
        _scope(conn, uk.org_id)
        assert _from_receipt(conn, uk_session, (receipt,), raw) == (False, digest)
        assert _rows(conn) == (
            [("fake", receipt.receipt_id, digest, "received")],
            [("fake", receipt.receipt_id, "call_second", 37, _AT, True)],
        )
        _assert_no_settlement(conn)
    with app_engine.begin() as conn:
        _scope(conn, india.org_id)
        assert _rows(conn) == ([], [])
        _assert_no_settlement(conn)

    for account, expected in ((uk, 1), (india, 0)):
        response = account.get(account.o(f"/billing/overview?month={_MONTH}"))
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["synthetic_usage_events"] == expected
        assert result["quota_consumed"] == result["quota_reserved"] == 0
        assert result["quota_available"] == 100

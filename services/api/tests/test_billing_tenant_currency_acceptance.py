"""Test that simulated billing stays tenant scoped and never settles usage."""

import hashlib
import hmac
import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from app.billing_fake_provider import FakeBillingEvent, FakeBillingEventKind
from app.billing_fake_storage import apply_fake_subscription_event
from app.billing_policy import PriceVersion
from app.billing_provenance import TrustedUsageContext, UsageOrigin
from app.billing_provider_replay import ProviderReplayConflict
from app.billing_quota_storage import create_quota_period
from app.billing_synthetic_ingestion import ingest_signed_synthetic_usage

NOW = datetime(2026, 12, 1, 0, 15, tzinfo=UTC)
SECRET = b"billing-acceptance-fake-secret-not-a-real-provider"


def _tenant(conn, organization_id):
    conn.execute(text("SELECT set_config('app.org_id', :org, true)"), {"org": organization_id})


def _trial(conn, organization_id, currency, amount):
    event = FakeBillingEvent("trial-1", organization_id, FakeBillingEventKind.TRIAL_ACTIVATED, NOW)
    body = json.dumps(
        {
            "event_id": event.event_id,
            "organization_id": organization_id,
            "kind": event.kind.value,
            "occurred_at": event.occurred_at.isoformat(),
        }
    ).encode()
    return apply_fake_subscription_event(
        conn, event=event, raw_body=body, initial_price=PriceVersion(f"pilot-{currency.lower()}", currency, amount)
    )


def _signed_usage(conn, context, occurred_at, *, units=30):
    body = json.dumps(
        {"event_id": "same-provider-event", "kind": "call_second", "units": units, "occurred_at": occurred_at}
    ).encode()
    timestamp = int(NOW.timestamp())
    signature = hmac.new(SECRET, f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return ingest_signed_synthetic_usage(
        conn,
        context=context,
        raw_body=body,
        timestamp=timestamp,
        signature_hex=signature,
        shared_secret=SECRET,
        now=timestamp,
    )


def _overview(account, month):
    response = account.get(account.o(f"/billing/overview?month={month}"))
    assert response.status_code == 200, response.text
    return response.json()


def test_signed_fake_usage_stays_tenant_scoped_and_never_consumes_billable_quota(make_account, app_engine):
    uk = make_account("billing-acceptance-uk@example.com")
    india = make_account("billing-acceptance-in@example.com")
    uk_context = TrustedUsageContext(uk.org_id, "fake", UsageOrigin.SYNTHETIC_HARNESS, True)
    india_context = TrustedUsageContext(india.org_id, "fake", UsageOrigin.SYNTHETIC_HARNESS, True)
    november_utc = "2026-12-01T05:29:59+05:30"
    december_utc = "2026-12-01T05:30:00+05:30"

    with app_engine.begin() as conn:
        _tenant(conn, uk.org_id)
        assert _trial(conn, uk.org_id, "GBP", 4900)
        assert not _trial(conn, uk.org_id, "GBP", 4900)
        assert create_quota_period(conn, organization_id=uk.org_id, period_key="2026-11", limit_units=100)
        assert _signed_usage(conn, uk_context, november_utc)
        assert not _signed_usage(conn, uk_context, november_utc)
        with pytest.raises(ProviderReplayConflict), conn.begin_nested():
            _signed_usage(conn, uk_context, december_utc)

    with app_engine.begin() as conn:
        _tenant(conn, india.org_id)
        assert _trial(conn, india.org_id, "INR", 299900)
        assert create_quota_period(conn, organization_id=india.org_id, period_key="2026-12", limit_units=200)
        assert _signed_usage(conn, india_context, december_utc, units=60)
        with pytest.raises(PermissionError), conn.begin_nested():
            _signed_usage(conn, uk_context, november_utc)

    for tenant, currency, price, month, other_month, limit in (
        (uk, "GBP", 4900, "2026-11", "2026-12", 100),
        (india, "INR", 299900, "2026-12", "2026-11", 200),
    ):
        overview = _overview(tenant, month)
        assert overview["organization_id"] == tenant.org_id
        assert overview["currency"] == currency
        assert overview["price_minor_units"] == price
        assert overview["state"] == "trialing"
        assert overview["synthetic_usage_events"] == 1
        assert overview["quota_consumed"] == 0
        assert overview["quota_reserved"] == 0
        assert overview["quota_available"] == limit
        assert _overview(tenant, other_month)["synthetic_usage_events"] == 0

    # Deliberately omit an organization predicate so DB isolation, not application filtering, is tested.
    for tenant, units, recorded_at in ((uk, 30, november_utc), (india, 60, december_utc)):
        with app_engine.begin() as conn:
            _tenant(conn, tenant.org_id)
            usage = conn.execute(text("SELECT organization_id, units, occurred_at FROM billing_usage_events")).all()
            assert [(str(org), value, stamp) for org, value, stamp in usage] == [
                (tenant.org_id, units, datetime.fromisoformat(recorded_at))
            ]
            inbox = conn.execute(text("SELECT organization_id, status FROM billing_provider_inbox")).all()
            assert sorted((str(org), status) for org, status in inbox) == [
                (tenant.org_id, "received"),
                (tenant.org_id, "reconciled"),
            ]
            assert conn.scalar(text("SELECT count(*) FROM billing_quota_reservations")) == 0

    assert india.get(uk.o("/billing/overview?month=2026-11")).status_code == 404
    assert uk.get(india.o("/billing/overview?month=2026-12")).status_code == 404

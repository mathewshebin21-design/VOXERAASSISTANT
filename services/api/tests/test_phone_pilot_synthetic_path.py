"""Composed private-pilot simulation, not audio, telephony, or launch acceptance.

Uses the existing destructive test harness only on positively verified disposable
PostgreSQL. All media observations, identities and attestation keys are fictional.
"""

from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from uuid import UUID

import httpx
import pytest
from sqlalchemy import text

from app.voice.phone_callback_transaction import CallbackTransactionRejected
from app.voice.phone_faq import Hours, PublishedFacts, answer_faq
from app.voice.phone_faq_publication import (
    Publication,
    PublicationHead,
    PublicationStatus,
    reviewed_content_digest,
    verify_publication,
)

from .test_desk import desk_team
from .test_phone_callback_transaction import (
    _assert_state,
    _persist,
    _scope,
    armed_callback,  # noqa: F401 (pytest fixture)
    redacted_engine,  # noqa: F401 (pytest fixture)
)


@pytest.fixture(autouse=True)
def _deny_external_http(monkeypatch):
    """Block actual HTTPX network transports, not TestClient's in-process ASGI transport."""

    def fail_sync(*_args, **_kwargs):
        pytest.fail("Unexpected outbound sync HTTP request")

    async def fail_async(*_args, **_kwargs):
        pytest.fail("Unexpected outbound async HTTP request")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fail_sync)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fail_async)


@pytest.fixture
def pilot_accounts():
    return {}


@pytest.fixture
def make_account(make_account, pilot_accounts):  # noqa: F811
    """Keep this module's existing armed fixture owner available for genuine Desk auth."""

    def remember(*args, **kwargs):
        account = make_account(*args, **kwargs)
        pilot_accounts[UUID(account.org_id)] = account
        return account

    return remember


def test_reviewed_faq_then_ordered_callback_requires_explicit_desk_receipt(
    armed_callback,  # noqa: F811 (imported fixture)
    redacted_engine,  # noqa: F811 (imported fixture)
    pilot_accounts,
):
    expected, envelope = armed_callback
    org = expected.binding.organization_id
    owner = pilot_accounts[org]
    (staff,) = desk_team(owner, "FictionalPilotStaff")

    now = datetime(2026, 1, 3, tzinfo=UTC)
    facts = PublishedFacts("Asia/Kolkata", regular_hours=(Hours(0, ((time(10), time(18)),)),))
    digest = reviewed_content_digest(facts)
    assert digest is not None
    head = PublicationHead(
        org, latest_version=1, source_epoch=1, source_fingerprint="a" * 64, reviewed_content_digest=digest
    )
    record = Publication(
        organization_id=org,
        version=1,
        source_epoch=1,
        source_fingerprint=head.source_fingerprint,
        reviewed_content_digest=digest,
        status=PublicationStatus.PUBLISHED,
        reviewed_by=UUID(owner.user_id),
        reviewed_at=now - timedelta(days=1),
        expires_at=now + timedelta(days=1),
        facts=facts,
    )
    reviewed = verify_publication(record, expected=head, now=now)
    assert reviewed is not None
    assert answer_faq("What are your opening hours on Monday?", reviewed) == (
        "The regular Monday hours are 10 am to 6 pm, local time."
    )
    assert verify_publication(record, expected=replace(head, source_epoch=2), now=now) is None

    # The bridge signs the modified envelope using a fictional fixture adapter.
    # A correctly signed early DTMF observation still cannot write a case.
    with redacted_engine.begin() as conn:
        _scope(conn, org)
        too_early = replace(envelope, digit_at_ms=envelope.playout_at_ms - 1)
        with pytest.raises(CallbackTransactionRejected):
            _persist(conn, expected, too_early)
        _assert_state(conn, 0, "armed")
    with redacted_engine.begin() as conn:
        _scope(conn, org)
        stored = _persist(conn, expected, envelope)
        assert stored.created
        _assert_state(conn, 1, "consumed")
    # Real in-process Desk sees the case only after the outer DB commit.
    listed = staff.get(staff.o("/cases?status=new"))
    assert listed.status_code == 200
    [case] = listed.json()
    assert case["id"] == str(stored.case_id)
    assert (case["kind"], case["source"], case["status"]) == ("callback", "phone_callback", "new")
    assert case["notification"] is None and case["staff_acknowledged_at"] is None

    detail = f"/cases/{stored.case_id}"
    claim = staff.post(staff.o(f"{detail}/claim"))
    assert claim.status_code == 200
    assert claim.json()["assigned_to"] == staff.user_id
    assert claim.json()["staff_acknowledged_at"] is None

    ack = staff.post(staff.o(f"{detail}/acknowledge"))
    assert ack.status_code == 200
    case = ack.json()
    assert case["staff_acknowledged_at"] is not None and case["staff_acknowledged_by"] == staff.user_id
    assert case["notification"] is None and case["resolution"] is None
    with redacted_engine.begin() as conn:
        _scope(conn, org)
        _assert_state(conn, 1, "consumed")
        for query in ("SELECT count(*) FROM staff_notification_attempts", "SELECT count(*) FROM appointments"):
            assert conn.execute(text(query)).scalar_one() == 0

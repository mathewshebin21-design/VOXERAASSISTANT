"""Defensive source/role regression on disposable schema 0016; no providers."""
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import text

from app.db import SessionLocal, set_tenant
from app.live import budget
from app.models import UsageKind
from tests.conftest import join


def _usage(org, account, month):
    result = account.get(f"/v1/orgs/{org}/usage/summary?month={month}")
    assert result.status_code == 200
    return result.json()


def _counts(engine, org):
    with engine.connect() as connection:
        return tuple(connection.execute(
            text("""SELECT
                (SELECT count(*) FROM usage_events WHERE organization_id = :org),
                (SELECT count(*) FROM audit_logs WHERE organization_id = :org AND action = 'usage.recorded'),
                (SELECT count(*) FROM live_reservations WHERE organization_id = :org)"""),
            {"org": org},
        ).one())


def test_member_source_and_runtime_compatibility(make_account, owner_engine, monkeypatch):
    owner = make_account("qa-owner@fixture.example")
    admin = make_account("qa-admin@fixture.example")
    viewer = make_account("qa-viewer@fixture.example")
    other = make_account("qa-separate@fixture.example")
    join(owner, admin, "admin")
    join(owner, viewer, "viewer")
    org, uid = UUID(owner.org_id), UUID(owner.user_id)
    now = datetime.now(UTC)
    month = now.strftime("%Y-%m")
    path = owner.o("/usage-events")
    event = {
        "kind": "llm_tokens", "source": "simulated", "quantity": "4.2500",
        "occurred_at": now.isoformat(), "idempotency_key": "fixture-simulation-1",
    }
    before = _usage(org, owner, month)
    assert _counts(owner_engine, org) == (0, 0, 0)
    # Existing owner/admin privileges allow ordinary simulation only.
    for account in (owner, admin):
        assert account.post(path, json={**event, "source": "live"}).status_code == 422
    assert viewer.post(path, json=event).status_code == 403
    assert other.post(path, json=event).status_code == 403
    assert _usage(org, owner, month) == before
    assert _counts(owner_engine, org) == _counts(owner_engine, UUID(other.org_id)) == (0, 0, 0)

    receipt = admin.post(path, json=event)
    assert receipt.status_code == 201 and receipt.json()["source"] == "simulated"
    replay = admin.post(path, json=event)
    assert replay.status_code == 200 and replay.json()["id"] == receipt.json()["id"]
    assert admin.post(path, json={**event, "quantity": "6"}).status_code == 409
    assert _counts(owner_engine, org) == (1, 1, 0)

    # These are fixture-only unit caps. Call the real internal storage methods,
    # not a provider or an HTTP live or billing entry point.
    monkeypatch.setattr(budget, "caps", lambda _kind: (100, 100))
    llm = UsageKind.llm_tokens
    key = "llm-fixture-runtime-1"
    for prefix in ("llm-", "setup-", "tts-"):
        assert admin.post(path, json={**event, "idempotency_key": prefix + "reserved-fixture"}).status_code == 422
    assert _counts(owner_engine, org) == (1, 1, 0)
    with SessionLocal() as db:
        set_tenant(db, org_id=org, user_id=uid)
        budget.reserve(db, org, llm, 10, key)
        assert budget.budget(db, org, llm).org_reserved == 10
    assert _counts(owner_engine, org) == (1, 1, 1)
    budget.settle(org, uid, llm, key, 4, "disposable budget fixture")
    with SessionLocal() as db:
        set_tenant(db, org_id=org, user_id=uid)
        final = budget.budget(db, org, llm)
        assert (final.org_used, final.org_reserved) == (4, 0)
        budget.charge(db, org, UsageKind.tts_characters, 3, "tts-fixture-runtime-2", "disposable budget fixture")
    total = _usage(org, owner, month)
    assert (Decimal(total["live"]["llm_tokens"]), Decimal(total["live"]["tts_characters"])) == (4, 3)
    assert Decimal(total["simulated"]["llm_tokens"]) == Decimal("4.2500")
    assert total["event_count"] == 3
    assert _counts(owner_engine, org) == (3, 1, 0)
    assert _counts(owner_engine, UUID(other.org_id)) == (0, 0, 0)
    print("PASS: ordinary simulation only, replay/tenant scoped, reserved keys excluded, internal reserve/settle and fixed unit charge unchanged; no provider.")

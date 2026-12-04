"""Queue durability during temporary unavailability; not permission to collect after hours."""

import pytest
from app.voice.phone_callback_transaction import CallbackTransactionRejected
from sqlalchemy import text

from .test_desk import desk_team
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


@pytest.mark.parametrize("initial_staff", ["none", "busy"])
def test_verified_case_waits_without_available_staff(
    armed_callback,  # noqa: F811
    redacted_engine,  # noqa: F811
    pilot_accounts,  # noqa: F811
    initial_staff,
    owner_engine,
):
    expected, envelope = armed_callback
    org = expected.binding.organization_id
    owner = pilot_accounts[org]
    staff = None
    if initial_staff == "busy":
        (staff,) = desk_team(owner, "FixtureBusy")
        assert staff.put(staff.o("/desk/presence"), json={"status": "busy"}).status_code == 200

    def roster():
        response = owner.get(owner.o("/desk/team"))
        assert response.status_code == 200
        return {row["user_id"]: row["status"] for row in response.json()}

    expected_roster = {owner.user_id: "offline"}
    if staff is not None:
        expected_roster[staff.user_id] = "busy"
    assert roster() == expected_roster
    assert owner.get(owner.o("/cases?status=new")).json() == []

    # A verified request is already authorized by the synthetic confirmation fixture.
    # This tests the storage and Desk mechanics, not admission while a business is closed.
    with redacted_engine.begin() as conn:
        _scope(conn, org)
        stored = _persist(conn, expected, envelope)
        assert stored.created
        _assert_state(conn, 1, "consumed")
    assert roster() == expected_roster
    with redacted_engine.begin() as conn:
        _scope(conn, org)
        with pytest.raises(CallbackTransactionRejected):
            _persist(conn, expected, envelope)
        _assert_state(conn, 1, "consumed")

    [case] = owner.get(owner.o("/cases?status=new")).json()
    assert case["id"] == str(stored.case_id)
    assert (case["kind"], case["source"], case["status"]) == ("callback", "phone_callback", "new")
    assert case["assigned_to"] is None
    assert case["staff_acknowledged_at"] is None and case["notification"] is None

    if staff is None:
        (staff,) = desk_team(owner, "FixtureNextShift")
    assert staff.put(staff.o("/desk/presence"), json={"status": "available"}).status_code == 200
    detail = f"/cases/{stored.case_id}"
    read = staff.get(staff.o(detail))
    assert read.status_code == 200 and read.json()["staff_acknowledged_at"] is None
    claim = staff.post(staff.o(detail + "/claim"))
    assert claim.status_code == 200 and claim.json()["staff_acknowledged_at"] is None
    ack = staff.post(staff.o(detail + "/acknowledge"))
    assert ack.status_code == 200 and ack.json()["staff_acknowledged_by"] == staff.user_id
    assert ack.json()["status"] == "in_progress" and ack.json()["resolution"] is None
    assert ack.json()["notification"] is None

    with owner_engine.connect() as conn:
        counts = conn.execute(
            text(
                "SELECT "
                "(SELECT count(*) FROM calls WHERE organization_id = :org), "
                "(SELECT count(*) FROM caller_messages WHERE organization_id = :org AND kind = 'callback'), "
                "(SELECT count(*) FROM caller_messages WHERE organization_id = :org AND kind = 'transfer'), "
                "(SELECT count(*) FROM phone_callback_receipts WHERE organization_id = :org), "
                "(SELECT count(*) FROM staff_notification_outbox WHERE organization_id = :org), "
                "(SELECT count(*) FROM staff_notification_attempts WHERE organization_id = :org), "
                "(SELECT count(*) FROM appointments WHERE organization_id = :org)"
            ), {"org": org},
        ).one()
    assert counts == (1, 1, 0, 1, 0, 0, 0)  # One input call fixture, no outbound/transfer case.

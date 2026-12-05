"""Manual urgent case recovery, actual Desk and org roles; disposable PostgreSQL only."""
import pytest
from sqlalchemy import text

from tests.conftest import join


@pytest.mark.parametrize("transition", ["removed", "demoted"])
def test_urgent_case_recovery_after_assignee_loses_staff_access(make_account, owner_engine, transition):
    owner = make_account("desk-owner@fixture.example")
    departing = make_account("desk-departing@fixture.example")
    successor = make_account("desk-successor@fixture.example")
    join(owner, departing, "staff")
    join(owner, successor, "staff")
    departing.org_id = successor.org_id = owner.org_id
    created = owner.post(owner.o("/cases"), json={
        "summary": "Fictional urgent request requiring staff review", "urgent": True, "assign_to_me": False,
    })
    assert created.status_code == 201
    case_id = created.json()["id"]
    detail = f"/cases/{case_id}"
    ack = f"{detail}/acknowledge"

    def unacknowledged(case, assignee, state):
        assert case["id"] == case_id and case["urgent"] is True
        assert case["assigned_to"] == assignee and case["status"] == state
        assert case["staff_acknowledged_at"] is None and case["staff_acknowledged_by"] is None
        assert case["notification"] is None

    assigned = departing.post(departing.o(f"{detail}/claim"))
    assert assigned.status_code == 200
    unacknowledged(assigned.json(), departing.user_id, "in_progress")
    member = owner.o(f"/members/{departing.user_id}")
    if transition == "removed":
        assert owner.delete(member).status_code == 204
        assert departing.get(departing.o(detail)).status_code == 404
        expected = 404
    else:
        assert owner.patch(member, json={"role": "viewer"}).status_code == 200
        assert departing.get(departing.o(detail)).status_code == 200
        expected = 403
    assert departing.post(departing.o(ack)).status_code == expected
    assert successor.post(successor.o(ack)).status_code == 409
    listed = successor.get(successor.o("/cases"))
    assert listed.status_code == 200
    unacknowledged(next(c for c in listed.json() if c["id"] == case_id), departing.user_id, "in_progress")

    cleared = owner.post(owner.o(f"{detail}/assign"), json={"user_id": None})
    assert cleared.status_code == 200
    unacknowledged(cleared.json(), None, "new")
    claimed = successor.post(successor.o(f"{detail}/claim"))
    assert claimed.status_code == 200
    unacknowledged(claimed.json(), successor.user_id, "in_progress")
    first = successor.post(successor.o(ack))
    replay = successor.post(successor.o(ack))
    assert first.status_code == replay.status_code == 200
    assert first.json()["staff_acknowledged_by"] == successor.user_id
    assert first.json()["staff_acknowledged_at"] is not None
    assert replay.json()["staff_acknowledged_at"] == first.json()["staff_acknowledged_at"]
    assert first.json()["urgent"] is True and first.json()["notification"] is None
    assert first.json()["status"] == "in_progress"
    with owner_engine.connect() as conn:
        assert conn.execute(text("""SELECT count(*) FROM audit_logs
            WHERE organization_id=:org AND target_id=:case AND action='case.staff_acknowledged'"""),
            {"org": owner.org_id, "case": case_id}).scalar_one() == 1
        assert tuple(conn.execute(text("""SELECT
            (SELECT count(*) FROM staff_notification_outbox WHERE organization_id=:org),
            (SELECT count(*) FROM staff_notification_attempts WHERE organization_id=:org),
            (SELECT count(*) FROM appointments WHERE organization_id=:org)"""),
            {"org": owner.org_id}).one()) == (0, 0, 0)
    print(f"PASS: urgent case after staff {transition} remains visible, explicit requeue and one acknowledgement, no notifications or booking.")

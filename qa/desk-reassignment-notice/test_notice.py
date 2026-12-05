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

    normal = owner.post(owner.o("/cases"), json={
        "summary": "Fictional routine request", "urgent": False, "assign_to_me": False,
    })
    assert normal.status_code == 201
    assert departing.post(departing.o(f"/cases/{normal.json()['id']}/claim")).status_code == 200
    assigned = departing.post(departing.o(f"{detail}/claim"))
    assert assigned.status_code == 200
    unacknowledged(assigned.json(), departing.user_id, "in_progress")
    assert assigned.json()["needs_reassignment"] is False
    assert owner.get(owner.o("/cases?needs_reassignment=true")).json() == []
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
    found = next(c for c in listed.json() if c["id"] == case_id)
    unacknowledged(found, departing.user_id, "in_progress")
    assert found["needs_reassignment"] is True
    assert successor.get(successor.o(detail)).json()["needs_reassignment"] is True
    attention = owner.get(owner.o("/cases?needs_reassignment=true&limit=1"))
    assert attention.status_code == 200 and [c["id"] for c in attention.json()] == [case_id]
    assert owner.get(owner.o(f"/cases/{normal.json()['id']}")).json()["needs_reassignment"] is False

    cleared = owner.post(owner.o(f"{detail}/assign"), json={"user_id": None})
    assert cleared.status_code == 200
    unacknowledged(cleared.json(), None, "new")
    assert cleared.json()["needs_reassignment"] is False
    assert owner.get(owner.o("/cases?needs_reassignment=true")).json() == []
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
    assert first.json()["needs_reassignment"] is False
    with owner_engine.connect() as conn:
        assert conn.execute(text("""SELECT count(*) FROM audit_logs
            WHERE organization_id=:org AND target_id=:case AND action='case.staff_acknowledged'"""),
            {"org": owner.org_id, "case": case_id}).scalar_one() == 1
        assert tuple(conn.execute(text("""SELECT
            (SELECT count(*) FROM staff_notification_outbox WHERE organization_id=:org),
            (SELECT count(*) FROM staff_notification_attempts WHERE organization_id=:org),
            (SELECT count(*) FROM appointments WHERE organization_id=:org)"""),
            {"org": owner.org_id}).one()) == (0, 0, 0)
    print(f"PASS: reassignment flag after staff {transition}, excludes routine cases, clears only on explicit requeue, one acknowledgement and no delivery.")

def test_acknowledged_resolved_and_healthy_assignments_do_not_need_reassignment(make_account):
    owner = make_account("notice-owner@fixture.example")
    worker = make_account("notice-worker@fixture.example")
    outsider = make_account("notice-outsider@fixture.example")
    join(owner, worker, "staff")
    worker.org_id = owner.org_id

    def urgent():
        response = owner.post(owner.o("/cases"), json={
            "summary": "Fictional urgent request", "urgent": True, "assign_to_me": False,
        })
        assert response.status_code == 201
        assert response.json()["needs_reassignment"] is False
        path = f"/cases/{response.json()['id']}"
        worker.post(worker.o(f"{path}/claim"))
        return path

    ack = urgent()
    assert worker.post(worker.o(f"{ack}/acknowledge")).status_code == 200
    resolved = urgent()
    assert worker.post(worker.o(f"{resolved}/resolve"), json={"resolution": "Closed by staff"}).status_code == 200
    healthy = urgent()
    assert owner.get(owner.o(healthy)).json()["needs_reassignment"] is False
    assert outsider.get(owner.o(healthy)).status_code == 404
    assert owner.delete(owner.o(f"/members/{worker.user_id}")).status_code == 204
    assert owner.get(owner.o(ack)).json()["needs_reassignment"] is False
    assert owner.get(owner.o(resolved)).json()["needs_reassignment"] is False
    assert owner.get(owner.o(healthy)).json()["needs_reassignment"] is True
    print("PASS: acknowledged, resolved, unassigned, healthy and foreign workspace cases do not show a false warning.")

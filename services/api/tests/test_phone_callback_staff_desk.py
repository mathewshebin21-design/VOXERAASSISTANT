"""Synthetic callback storage to explicit staff receipt; no phone or provider route."""

import uuid

from sqlalchemy import text

from app.voice.phone_callback_storage import VerifiedPhoneCallback, store_phone_callback

from .conftest import join
from .test_desk import desk_team
from .test_phone_callback_storage import _scope, quiet_app_engine  # noqa: F401 (pytest fixture)


def test_saved_callback_requires_explicit_desk_acknowledgement(make_account, owner_engine, quiet_app_engine):  # noqa: F811
    owner = make_account("callback-desk-owner@example.com")
    staff, other_staff = desk_team(owner, "Desk-Sam", "Desk-Kim")
    viewer = make_account("callback-desk-viewer@example.com")
    join(owner, viewer, "viewer")
    viewer.org_id = owner.org_id
    outsider = make_account("callback-desk-outsider@example.com")
    proof = VerifiedPhoneCallback(
        organization_id=uuid.UUID(owner.org_id),
        call_id=uuid.uuid4(),
        call_ref="room-synthetic-desk-callback",
        proof_hmac=b"c" * 32,
        digest_key_version=1,
        caller_name="Fictional Caller",
        caller_phone="+447700900123",
        summary="Fictional callback enquiry",
    )
    with owner_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO calls "
                "(id, organization_id, channel, status, external_ref, ai_disclosure_played, "
                "recording_notice_played, transcript_retained) "
                "VALUES (:call, :org, 'phone', 'in_progress', :ref, true, true, false)"
            ),
            {"call": proof.call_id, "org": proof.organization_id, "ref": proof.call_ref},
        )
    with quiet_app_engine.begin() as conn:
        _scope(conn, proof.organization_id)
        stored = store_phone_callback(conn, proof)
        assert stored.created
    detail = f"/cases/{stored.case_id}"
    ack = f"{detail}/acknowledge"

    for actor, path in ((owner, "/cases?status=new"), (staff, "/cases?status=new")):
        found = actor.get(actor.o(path))
        assert found.status_code == 200
        [case] = found.json()
        assert case["id"] == str(stored.case_id)
        assert case["kind"] == "callback" and case["source"] == "phone_callback"
        assert case["status"] == "new" and case["assigned_to"] is None
        assert case["staff_acknowledged_at"] is None and case["staff_acknowledged_by"] is None
        assert case["notification"] is None

    claimed = staff.post(staff.o(f"{detail}/claim"))
    assert claimed.status_code == 200
    assert claimed.json()["status"] == "in_progress"
    assert claimed.json()["assigned_to"] == staff.user_id
    assert claimed.json()["staff_acknowledged_at"] is None
    assert claimed.json()["notification"] is None
    assert viewer.post(viewer.o(ack)).status_code == 403
    assert outsider.get(outsider.o(detail)).status_code == 404
    assert outsider.post(outsider.o(ack)).status_code == 404
    assert other_staff.post(other_staff.o(ack)).status_code == 409

    first = staff.post(staff.o(ack))
    assert first.status_code == 200
    timestamp = first.json()["staff_acknowledged_at"]
    assert timestamp is not None
    for observed in (first, staff.post(staff.o(ack)), owner.get(owner.o(detail))):
        assert observed.status_code == 200
        case = observed.json()
        assert case["staff_acknowledged_at"] == timestamp and case["staff_acknowledged_by"] == staff.user_id
        assert case["status"] == "in_progress"
        assert case["notification"] is None
        assert case["resolution"] is None

    with owner_engine.connect() as conn:
        [event] = conn.execute(
            text(
                "SELECT actor_user_id, details FROM audit_logs WHERE organization_id = :org "
                "AND target_id = :case AND action = 'case.staff_acknowledged'"
            ),
            {"org": proof.organization_id, "case": str(stored.case_id)},
        ).all()
        assert str(event.actor_user_id) == staff.user_id
        assert event.details == {"channel": "staff_desk", "evidence": "explicit_staff_action"}
        counts = conn.execute(
            text(
                "SELECT "
                "(SELECT count(*) FROM phone_callback_receipts WHERE organization_id = :org), "
                "(SELECT count(*) FROM staff_notification_outbox WHERE organization_id = :org), "
                "(SELECT count(*) FROM staff_notification_attempts WHERE organization_id = :org), "
                "(SELECT count(*) FROM appointments WHERE organization_id = :org)"
            ),
            {"org": proof.organization_id},
        ).one()
        assert counts == (1, 0, 0, 0)

"""Disposable integration of real signed sessions/memberships with a FAQ review fixture.

No product reviewer table, permission, route, or publication is added.
The grant and generation values are fictional; this test proves fresh
restricted-role reads of actual login and memberships, not production locking.
"""

from dataclasses import dataclass, replace
from uuid import UUID

from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.db import set_tenant
from app.deps import current_principal, org_context
from app.models import AuthSession, Membership, Role
from app.voice import phone_faq_reviewer_grant as grants

from .conftest import join

GRANT = UUID(int=41001)
PREVIEW = UUID(int=41002)
DIGEST = "a" * 64


@dataclass(frozen=True)
class FixtureGrant:
    organization: UUID
    user: UUID
    membership: UUID
    grant_id: UUID = GRANT
    generation: int = 1
    active: bool = True


def session_identity(account, db):
    token = account.tokens["access_token"]
    principal = current_principal(db, HTTPAuthorizationCredentials(scheme="Bearer", credentials=token))
    assert principal.user.id == UUID(account.user_id)
    return principal


def bound_review(db, *, org, user, sid, grant):
    """Test-only projection using real persisted models, never stale ORM entities."""
    if grant is None or grant.active is not True or (grant.organization, grant.user) != (org, user):
        return None
    set_tenant(db, org_id=org, user_id=user)
    row = db.execute(
        select(Membership.id.label("membership_id"), Membership.role, AuthSession.id.label("session_id"))
        .join(AuthSession, AuthSession.user_id == Membership.user_id)
        .where(
            Membership.organization_id == org,
            Membership.user_id == user,
            AuthSession.id == sid,
            AuthSession.revoked_at.is_(None),
            AuthSession.expires_at > func.clock_timestamp(),
        )
    ).one_or_none()
    # Explicit current-restrictive fixture policy; existing admin or owner rank
    # alone never supplies a grant. Membership/session generations aren't
    # implemented in the real schema; these constant values test shape only.
    if row is None or row.membership_id != grant.membership or row.role is not Role.admin:
        return None
    binding = grants.ReviewerBinding(
        org, user, row.membership_id, 1, grant.grant_id, grant.generation, row.session_id, 1
    )
    return grants.CurrentReviewer(binding, True, True, True, True)


def synthetic_pin(org, current):
    scope = grants.ReviewScope(org, PREVIEW, 1, DIGEST)
    return grants.PinnedReviewerDecision(current.binding, scope), scope


def open_context(owner, reviewer, db):
    organization = UUID(owner.org_id)
    principal = session_identity(reviewer, db)
    ctx = org_context(organization, db, principal)
    grant = FixtureGrant(organization, principal.user.id, ctx.membership.id)
    return principal, ctx, grant


def assert_restricted_fixture(db):
    # This readback is not a substitute for selecting the disposable CI
    # endpoint *before* the suite's Alembic and truncate fixtures run.
    row = db.execute(
        text("""
        SELECT current_database(), current_user, session_user,
            NOT (rolsuper OR rolbypassrls)
        FROM pg_roles WHERE rolname=current_user
        """)
    ).one()
    assert row == ("voxera_test", "voxera_app", "voxera_app", True)


def test_uses_real_auth_session_exact_tenant_and_explicit_grant(make_account, app_engine):
    owner = make_account("faq-approve-owner@example.com")
    reviewer = make_account("faq-approve-reviewer@example.com")
    outsider = make_account("faq-approve-outsider@example.com")
    join(owner, reviewer, "admin")
    with Session(app_engine) as db:
        assert_restricted_fixture(db)
        principal, ctx, grant = open_context(owner, reviewer, db)
        org, user, sid = ctx.org_id, principal.user.id, principal.session_id
        current = bound_review(db, org=org, user=user, sid=sid, grant=grant)
        assert current is not None
        pin, scope = synthetic_pin(org, current)
        assert grants.reviewer_decision_is_current(pin, expected=scope, current=current)
        assert bound_review(db, org=org, user=user, sid=sid, grant=None) is None
        assert bound_review(db, org=org, user=user, sid=sid, grant=replace(grant, active=False)) is None
        outsider_sid = session_identity(outsider, db).session_id
        assert bound_review(db, org=org, user=user, sid=outsider_sid, grant=grant) is None
        other_org = UUID(outsider.org_id)
        assert bound_review(db, org=other_org, user=user, sid=sid, grant=replace(grant, organization=other_org)) is None


def test_revoked_final_session_and_relogin_cannot_reuse_exact_old_decision(make_account, app_engine):
    owner = make_account("faq-logout-owner@example.com")
    reviewer = make_account("faq-logout-reviewer@example.com")
    join(owner, reviewer, "admin")
    with Session(app_engine) as db:
        principal, ctx, grant = open_context(owner, reviewer, db)
        org, user, sid = ctx.org_id, principal.user.id, principal.session_id
        before = db.get(AuthSession, sid)
        current = bound_review(db, org=org, user=user, sid=sid, grant=grant)
        assert before is not None and before.revoked_at is None and current is not None
        pin, scope = synthetic_pin(org, current)
        assert reviewer.post("/v1/auth/logout").status_code == 204
        # The tracked ORM object was loaded before the other connection committed.
        assert before.revoked_at is None
        assert bound_review(db, org=org, user=user, sid=sid, grant=grant) is None
        login = reviewer.client.post("/v1/auth/login", json={"email": reviewer.email, "password": reviewer.password})
        assert login.status_code == 200
        new = current_principal(
            db, HTTPAuthorizationCredentials(scheme="Bearer", credentials=login.json()["access_token"])
        )
        actual = bound_review(db, org=org, user=user, sid=new.session_id, grant=grant)
        assert actual is not None and new.session_id != sid
        assert not grants.reviewer_decision_is_current(pin, expected=scope, current=actual)


def test_demotion_leave_and_rejoin_are_reread_not_cached(make_account, app_engine):
    owner = make_account("faq-demote-owner@example.com")
    reviewer = make_account("faq-demote-reviewer@example.com")
    join(owner, reviewer, "admin")
    with Session(app_engine) as db:
        principal, ctx, grant = open_context(owner, reviewer, db)
        org, user, sid = ctx.org_id, principal.user.id, principal.session_id
        current = bound_review(db, org=org, user=user, sid=sid, grant=grant)
        assert current is not None
        cached = ctx.membership
        pin, scope = synthetic_pin(org, current)
        member = owner.o(f"/members/{user}")
        assert owner.patch(member, json={"role": "staff"}).status_code == 200
        assert cached.role is Role.admin  # old ORM state is not authority
        assert bound_review(db, org=org, user=user, sid=sid, grant=grant) is None
        assert owner.delete(member).status_code == 204
        assert bound_review(db, org=org, user=user, sid=sid, grant=grant) is None
        join(owner, reviewer, "admin")
        assert bound_review(db, org=org, user=user, sid=sid, grant=grant) is None
        new_id = db.scalar(select(Membership.id).where(Membership.organization_id == org, Membership.user_id == user))
        assert new_id is not None and new_id != cached.id
        new_grant = replace(grant, membership=new_id, generation=2)
        actual = bound_review(db, org=org, user=user, sid=sid, grant=new_grant)
        assert actual is not None
        assert not grants.reviewer_decision_is_current(pin, expected=scope, current=actual)


def test_expired_session_boundary_is_read_from_server_time(make_account, app_engine, owner_engine):
    owner = make_account("faq-expire-owner@example.com")
    reviewer = make_account("faq-expire-reviewer@example.com")
    join(owner, reviewer, "admin")
    with Session(app_engine) as db:
        principal, ctx, grant = open_context(owner, reviewer, db)
        org, user, sid = ctx.org_id, principal.user.id, principal.session_id
        assert bound_review(db, org=org, user=user, sid=sid, grant=grant) is not None
        with owner_engine.begin() as owner_db:
            changed = owner_db.execute(
                text("UPDATE auth_sessions SET expires_at=clock_timestamp() WHERE id=:sid AND user_id=:user"),
                {"sid": sid, "user": user},
            )
            assert changed.rowcount == 1
        assert bound_review(db, org=org, user=user, sid=sid, grant=grant) is None

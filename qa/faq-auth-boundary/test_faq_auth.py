"""No product route. Real disposable API login and tenant bindings, fictional reviewer grant."""

from dataclasses import replace
from typing import Annotated
from uuid import UUID

from app.deps import DB, OrgContext, org_context
from app.models import AuthSession, Membership, Role, User
from app.security import decode_access_token
from app.voice.phone_faq_reviewer_grant import (
    CurrentReviewer,
    PinnedReviewerDecision,
    ReviewerBinding,
    ReviewScope,
    reviewer_decision_is_current,
)
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from tests.conftest import join

# These grant and generation structures are owner-seeded fixture values. They
# cannot authorize anything outside this test ASGI process and are not locks.
APPROVAL_ROLES = frozenset({Role.admin, Role.manager, Role.staff})


def fixture_binding(db, ctx, fixture_grants):
    row = db.execute(
        select(Membership.id, Membership.role, AuthSession.revoked_at, AuthSession.expires_at, func.clock_timestamp())
        .select_from(Membership)
        .join(User, User.id == Membership.user_id)
        .join(AuthSession, AuthSession.user_id == User.id)
        .where(
            Membership.organization_id == ctx.org_id,
            Membership.user_id == ctx.user.id,
            AuthSession.id == ctx.principal.session_id,
        )
    ).one_or_none()
    grant = fixture_grants.get((ctx.org_id, ctx.user.id))
    if row is None or grant is None or row.revoked_at is not None or row.expires_at <= row[4]:
        return None
    grant_id, granted_membership, grant_generation, active = grant
    return CurrentReviewer(
        ReviewerBinding(ctx.org_id, ctx.user.id, row.id, 1, grant_id, grant_generation, ctx.principal.session_id, 1),
        account_active=True,
        session_active=True,
        eligible=row.role in APPROVAL_ROLES and row.id == granted_membership,
        grant_active=active,
    )


def test_real_signed_principals_gate_fictional_review_grant(make_account, owner_engine):
    owner = make_account("faq-bound-owner@e2e.example")
    reviewer = make_account("faq-bound-reviewer@e2e.example")
    other_admin = make_account("faq-bound-admin@e2e.example")
    outsider = make_account("faq-bound-outsider@e2e.example")
    join(owner, reviewer, "admin")
    join(owner, other_admin, "admin")
    org = UUID(owner.org_id)
    uid = UUID(reviewer.user_id)
    sid = UUID(decode_access_token(reviewer.tokens["access_token"])["sid"])
    with owner_engine.begin() as conn:
        membership_id = conn.execute(
            select(Membership.id).where(Membership.organization_id == org, Membership.user_id == uid)
        ).scalar_one()

    scope = ReviewScope(org, UUID(int=8201), 3, "ab" * 32)
    grant_id = UUID(int=8202)
    pinned = PinnedReviewerDecision(ReviewerBinding(org, uid, membership_id, 1, grant_id, 1, sid, 1), scope)
    grants = {(org, uid): (grant_id, membership_id, 1, True)}
    api = FastAPI()

    @api.post("/fixture/orgs/{org_id}/proposals/{proposal}/verify")
    def verify(proposal: UUID, ctx: Annotated[OrgContext, Depends(org_context)], db: DB):
        # Lookup a fixed stored fictional preview, not any body-supplied fact,
        # signer, membership, tenant, session, role, or current generation.
        if ctx.org_id != scope.organization_id or proposal != scope.proposal_id:
            raise HTTPException(404)
        if ctx.user.id == UUID(owner.user_id):
            raise HTTPException(403)
        current = fixture_binding(db, ctx, grants)
        if not reviewer_decision_is_current(pinned, expected=scope, current=current):
            raise HTTPException(403)
        return {"review_allowed": True}

    route = f"/fixture/orgs/{org}/proposals/{scope.proposal_id}/verify"
    with TestClient(api) as verifier:

        def call(account=None, path=route):
            return verifier.post(path, headers=account.headers if account else None)

        assert call().status_code == 401
        assert verifier.post(route, headers={"Authorization": "Bearer synthetic-bad"}).status_code == 401
        assert call(outsider).status_code == 404
        assert call(owner).status_code == 403  # cannot self-review, even as owner
        assert call(other_admin).status_code == 403  # generic admin grants no FAQ approval
        assert call(reviewer, route.replace(str(scope.proposal_id), str(UUID(int=8204)))).status_code == 404
        verified = call(reviewer)
        assert verified.status_code == 200 and verified.json() == {"review_allowed": True}

        grants[(org, uid)] = (grant_id, membership_id, 1, False)
        assert call(reviewer).status_code == 403
        grants[(org, uid)] = (grant_id, membership_id, 2, True)
        assert call(reviewer).status_code == 403  # regrant cannot revive pinned old decision
        pinned = replace(pinned, binding=replace(pinned.binding, grant_generation=2))
        assert call(reviewer).status_code == 200  # only a freshly pinned fixture decision can pass

        assert owner.patch(owner.o(f"/members/{uid}"), json={"role": "viewer"}).status_code == 200
        assert call(reviewer).status_code == 403
        assert owner.delete(owner.o(f"/members/{uid}")).status_code == 204
        assert call(reviewer).status_code == 404
        join(owner, reviewer, "admin")
        assert call(reviewer).status_code == 403  # new membership ID does not resurrect this grant

        with owner_engine.begin() as conn:
            new_membership = conn.execute(
                select(Membership.id).where(Membership.organization_id == org, Membership.user_id == uid)
            ).scalar_one()
        assert new_membership != membership_id
        grants[(org, uid)] = (grant_id, new_membership, 3, True)
        pinned = replace(pinned, binding=replace(pinned.binding, membership_id=new_membership, grant_generation=3))
        assert call(reviewer).status_code == 200
        assert reviewer.post("/v1/auth/logout", json={}).status_code == 204
        assert call(reviewer).status_code == 401

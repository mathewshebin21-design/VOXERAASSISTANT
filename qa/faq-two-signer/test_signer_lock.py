"""Disposable only: row incarnation and role generation from real API writers."""

from uuid import UUID

import pytest
from psycopg.errors import CheckViolation, InsufficientPrivilege
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from tests.conftest import join

FUNCTION = """
CREATE FUNCTION public.fixture_membership_review_generation()
RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF TG_OP='INSERT' THEN
    IF NEW.fixture_review_generation IS DISTINCT FROM 1 THEN
      RAISE EXCEPTION 'fixture review generation is server-controlled' USING ERRCODE='23514';
    END IF;
  ELSE
    IF (NEW.id,NEW.organization_id,NEW.user_id) IS DISTINCT FROM (OLD.id,OLD.organization_id,OLD.user_id) THEN
      RAISE EXCEPTION 'fixture membership identity is immutable' USING ERRCODE='23514';
    END IF;
    IF NEW.fixture_review_generation IS DISTINCT FROM OLD.fixture_review_generation THEN
      RAISE EXCEPTION 'fixture review generation is server-controlled' USING ERRCODE='23514';
    END IF;
    IF NEW.role IS DISTINCT FROM OLD.role THEN
      NEW.fixture_review_generation := OLD.fixture_review_generation + 1;
    END IF;
  END IF;
  RETURN NEW;
END;
$$
"""


@pytest.fixture
def fixture_epoch(owner_engine):
    with owner_engine.begin() as conn:
        conn.execute(
            text("""
            ALTER TABLE public.memberships ADD COLUMN fixture_review_generation bigint
            NOT NULL DEFAULT 1 CHECK (fixture_review_generation>0)
        """)
        )
        conn.execute(text(FUNCTION))
        conn.execute(
            text("REVOKE ALL ON FUNCTION public.fixture_membership_review_generation() FROM PUBLIC, voxera_app")
        )
        conn.execute(
            text("""
            CREATE TRIGGER fixture_generation BEFORE INSERT OR UPDATE ON public.memberships
            FOR EACH ROW EXECUTE FUNCTION public.fixture_membership_review_generation()
        """)
        )
    yield
    with owner_engine.begin() as conn:
        conn.execute(text("DROP TRIGGER fixture_generation ON public.memberships"))
        conn.execute(text("DROP FUNCTION public.fixture_membership_review_generation()"))
        conn.execute(text("ALTER TABLE public.memberships DROP COLUMN fixture_review_generation"))


def scoped(conn, org, actor):
    conn.execute(
        text("SELECT set_config('app.org_id',:org,true),set_config('app.user_id',:actor,true)"),
        {"org": str(org), "actor": str(actor)},
    )


def test_actual_role_edits_do_not_revive_old_review_binding(make_account, app_engine, fixture_epoch):
    owner = make_account("generation-owner@e2e.example")
    reviewer = make_account("generation-reviewer@e2e.example")
    outsider = make_account("generation-outsider@e2e.example")
    join(owner, reviewer, "admin")
    org, admin, peer = UUID(owner.org_id), UUID(owner.user_id), UUID(reviewer.user_id)
    read = text("""
        SELECT id, role::text, fixture_review_generation FROM public.memberships
        WHERE organization_id=:org AND user_id=:peer
    """)
    args = {"org": org, "peer": peer}

    def current(actor=admin, tenant=org):
        with app_engine.begin() as conn:
            scoped(conn, tenant, actor)
            assert conn.execute(
                text("SELECT session_user,current_user,row_security_active('public.memberships')")
            ).one() == ("voxera_app", "voxera_app", True)
            return conn.execute(read, args).one_or_none()

    prior = current()
    assert prior is not None and (prior.role, prior.fixture_review_generation) == ("admin", 1)
    assert outsider.get(owner.o("/members")).status_code == 404
    assert current(UUID(outsider.user_id), UUID(outsider.org_id)) is None
    route = owner.o(f"/members/{peer}")
    assert reviewer.put(owner.o("/design/me"), json={"design": "flow"}).status_code == 200
    assert owner.patch(route, json={"role": "admin"}).status_code == 200
    assert current() == prior
    assert owner.patch(route, json={"role": "viewer"}).status_code == 200
    assert current() == (prior.id, "viewer", 2)
    assert owner.patch(route, json={"role": "admin"}).status_code == 200
    restored = current()
    assert restored == (prior.id, "admin", 3) and restored != prior

    # A direct write cannot put the earlier epoch back. Failed fixture action rolls back.
    with pytest.raises(DBAPIError) as err, app_engine.begin() as conn:
        scoped(conn, org, admin)
        conn.execute(
            text("""
                UPDATE public.memberships SET fixture_review_generation=1
                WHERE organization_id=:org AND user_id=:peer
            """),
            args,
        )
    assert isinstance(err.value.orig, CheckViolation)
    with pytest.raises(DBAPIError) as err, app_engine.begin() as conn:
        scoped(conn, org, admin)
        conn.execute(text("ALTER TABLE public.memberships DISABLE TRIGGER fixture_generation"))
    assert isinstance(err.value.orig, InsufficientPrivilege)
    assert current() == restored

    assert owner.delete(route).status_code == 204
    assert current() is None
    join(owner, reviewer, "admin")
    rejoined = current()
    assert rejoined != restored and rejoined.id != prior.id and rejoined.fixture_review_generation == 1


def test_pair_locks_recheck_actual_signed_memberships_and_sessions(make_account, app_engine, fixture_epoch):
    from dataclasses import replace

    from app.security import decode_access_token
    from authority_lock import PinnedSigner, lock_both_signers

    author = make_account("signer-owner@e2e.example")
    reviewer = make_account("signer-reviewer@e2e.example")
    unrelated = make_account("signer-foreign@e2e.example")
    join(author, reviewer, "admin")
    org = UUID(author.org_id)
    reviewer_uid = UUID(reviewer.user_id)

    def pin(account, current_tenant):
        claims = decode_access_token(account.tokens["access_token"])
        uid = UUID(claims["sub"])
        assert uid == UUID(account.user_id)
        with app_engine.begin() as conn:
            scoped(conn, current_tenant, uid)
            record = conn.execute(
                text(
                    "SELECT id,fixture_review_generation FROM memberships WHERE organization_id=:org AND user_id=:uid"
                ),
                {"org": current_tenant, "uid": uid},
            ).one()
        return PinnedSigner(uid, UUID(claims["sid"]), record.id, record.fixture_review_generation)

    a, b = pin(author, org), pin(reviewer, org)
    other = pin(unrelated, UUID(unrelated.org_id))

    def gate(proposer=a, review=b):
        with app_engine.begin() as conn:
            scoped(conn, org, reviewer_uid)
            return lock_both_signers(conn, trusted_tenant=org, proposer=proposer, reviewer=review)

    assert gate()
    assert not gate(review=other)
    assert not gate(review=replace(b, session_id=a.session_id))
    assert not gate(proposer=b, review=b)
    assert author.patch(author.o(f"/members/{reviewer_uid}"), json={"role": "viewer"}).status_code == 200
    assert not gate()
    assert author.patch(author.o(f"/members/{reviewer_uid}"), json={"role": "admin"}).status_code == 200
    assert not gate()
    new_pin = pin(reviewer, org)
    assert gate(review=new_pin)
    assert author.post("/v1/auth/logout", json={}).status_code == 204
    assert not gate(review=new_pin)

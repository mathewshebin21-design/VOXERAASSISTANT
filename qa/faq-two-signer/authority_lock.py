"""Non-production transaction adapter draft. No API route or connection factory."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text


@dataclass(frozen=True)
class PinnedSigner:
    user_id: UUID
    session_id: UUID
    membership_id: UUID
    membership_generation: int


def _valid_pin(pin):
    return (
        type(pin) is PinnedSigner
        and all(type(v) is UUID and v.int != 0 for v in (pin.user_id, pin.session_id, pin.membership_id))
        and type(pin.membership_generation) is int
        and 0 < pin.membership_generation < 1 << 63
    )


_USER = text("SELECT id FROM public.users WHERE id=:actor FOR KEY SHARE")
_SESSION = text("""
SELECT revoked_at,expires_at FROM public.auth_sessions
WHERE id=:session AND user_id=:actor FOR SHARE
""")
_MEMBER = text("""
SELECT role::text,fixture_review_generation FROM public.memberships
WHERE id=:membership AND organization_id=:org AND user_id=:actor FOR SHARE
""")


def lock_both_signers(conn, *, trusted_tenant, proposer, reviewer):
    """Hold both current principals through caller's commit. Does NOT authorize a grant.

    Caller must establish verified, trusted principal identifiers in the same
    transaction and check tenant RLS, exact proposal/grant/expiry afterwards.
    Never supply a product owner connection or make this helper an endpoint.
    """
    if (
        type(trusted_tenant) is not UUID
        or trusted_tenant.int == 0
        or not _valid_pin(proposer)
        or not _valid_pin(reviewer)
        or proposer.user_id == reviewer.user_id
        or proposer.session_id == reviewer.session_id
        or proposer.membership_id == reviewer.membership_id
    ):
        return False
    pins = (proposer, reviewer)
    for pin in sorted(pins, key=lambda p: p.user_id):
        if conn.execute(_USER, {"actor": pin.user_id}).scalar_one_or_none() is None:
            return False
    sessions = {}
    for pin in sorted(pins, key=lambda p: p.session_id):
        row = conn.execute(_SESSION, {"session": pin.session_id, "actor": pin.user_id}).one_or_none()
        if row is None:
            return False
        sessions[pin.user_id] = row
    memberships = {}
    for pin in sorted(pins, key=lambda p: p.membership_id):
        row = conn.execute(
            _MEMBER, {"membership": pin.membership_id, "org": trusted_tenant, "actor": pin.user_id}
        ).one_or_none()
        if row is None:
            return False
        memberships[pin.user_id] = row
    now = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
    return (
        all(row.revoked_at is None and row.expires_at > now for row in sessions.values())
        and all(memberships[pin.user_id].fixture_review_generation == pin.membership_generation for pin in pins)
        and memberships[proposer.user_id].role == "owner"
        and memberships[reviewer.user_id].role in {"admin", "manager", "staff"}
    )

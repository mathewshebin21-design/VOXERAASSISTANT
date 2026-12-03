"""Pure comparison of a trusted pinned reviewer decision to current authority.

Does not authenticate a session, issue a grant, read membership, or publish.
Durable callers must re-read all binding fields under the shared authority
fence and advance generations monotonically on relevant changes. Do not
construct trusted pins from unverified client fields or role names.
"""

from dataclasses import dataclass
from hmac import compare_digest
from uuid import UUID

from . import phone_faq_publication as faq


@dataclass(frozen=True)
class ReviewerBinding:
    organization_id: UUID
    user_id: UUID
    membership_id: UUID
    membership_generation: int
    grant_id: UUID
    grant_generation: int
    session_id: UUID
    session_generation: int


@dataclass(frozen=True)
class ReviewScope:
    organization_id: UUID
    proposal_id: UUID
    proposal_revision: int
    content_digest: str


@dataclass(frozen=True)
class PinnedReviewerDecision:
    binding: ReviewerBinding
    scope: ReviewScope


@dataclass(frozen=True)
class CurrentReviewer:
    binding: ReviewerBinding
    account_active: bool
    session_active: bool
    eligible: bool
    grant_active: bool


def _identity(value: UUID) -> bool:
    return type(value) is UUID and value.int != 0


def _valid_binding(value: ReviewerBinding) -> bool:
    return (
        type(value) is ReviewerBinding
        and all(
            _identity(identity)
            for identity in (
                value.organization_id,
                value.user_id,
                value.membership_id,
                value.grant_id,
                value.session_id,
            )
        )
        and all(
            faq._counter(generation, 1)
            for generation in (value.membership_generation, value.grant_generation, value.session_generation)
        )
    )


def _valid_scope(scope: ReviewScope) -> bool:
    return (
        type(scope) is ReviewScope
        and _identity(scope.organization_id)
        and _identity(scope.proposal_id)
        and faq._counter(scope.proposal_revision, 1)
        and type(scope.content_digest) is str
        and faq._fingerprint(scope.content_digest)
    )


def reviewer_decision_is_current(
    pin: PinnedReviewerDecision | None,
    *,
    expected: ReviewScope,
    current: CurrentReviewer | None,
) -> bool:
    return (
        type(pin) is PinnedReviewerDecision
        and type(current) is CurrentReviewer
        and _valid_binding(pin.binding)
        and _valid_binding(current.binding)
        and pin.binding == current.binding
        and all(
            flag is True
            for flag in (current.account_active, current.session_active, current.eligible, current.grant_active)
        )
        and _valid_scope(pin.scope)
        and _valid_scope(expected)
        and pin.scope.organization_id == expected.organization_id == current.binding.organization_id
        and pin.scope.proposal_id == expected.proposal_id
        and pin.scope.proposal_revision == expected.proposal_revision
        and compare_digest(pin.scope.content_digest, expected.content_digest)
    )

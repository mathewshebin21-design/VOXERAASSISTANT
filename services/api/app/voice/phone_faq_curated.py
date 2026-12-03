"""Unwired curated FAQ state transitions. No profiles, network, routes or storage.

Inputs are coherent server-owned snapshots, not authentication. A durable
adopter must lock/re-read source, head, proposal and authority, then consume
the exact preview and append the revision atomically. An in-memory success
has not published anything.
"""

from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from hmac import compare_digest
from uuid import UUID

from . import phone_faq
from . import phone_faq_publication as faq
from . import phone_faq_review as review
from . import phone_faq_reviewer_grant as grants


@dataclass(frozen=True)
class ProposerBinding:
    organization_id: UUID
    user_id: UUID
    membership_id: UUID
    membership_generation: int
    session_id: UUID
    session_generation: int


def _valid_proposer(binding: ProposerBinding | None) -> bool:
    return (
        type(binding) is ProposerBinding
        and all(
            type(value) is UUID and value.int != 0
            for value in (binding.organization_id, binding.user_id, binding.membership_id, binding.session_id)
        )
        and faq._counter(binding.membership_generation, 1)
        and faq._counter(binding.session_generation, 1)
    )


@dataclass(frozen=True)
class CuratedDraft:
    organization_id: UUID
    source_epoch: int = 0
    preview_revision: int = 0
    facts: phone_faq.PublishedFacts | None = None
    active: review.PinnedReview | None = None
    pinned_proposer: ProposerBinding | None = None


def source_fingerprint(facts: phone_faq.PublishedFacts | None) -> str | None:
    digest = faq.reviewed_content_digest(facts)
    return sha256(("voxera.faq.curated-source.v1:" + digest).encode("ascii")).hexdigest() if digest else None


def _valid_draft(state: CuratedDraft, organization_id: UUID) -> bool:
    return (
        type(state) is CuratedDraft
        and faq._identity(state.organization_id)
        and faq._identity(organization_id)
        and state.organization_id == organization_id
        and faq._counter(state.source_epoch, 0)
        and faq._counter(state.preview_revision, 0)
        and (
            (state.active is None and state.pinned_proposer is None)
            or (type(state.active) is review.PinnedReview and _valid_proposer(state.pinned_proposer))
        )
    )


def replace_source(
    state: CuratedDraft,
    *,
    organization_id: UUID,
    expected_epoch: int,
    facts: phone_faq.PublishedFacts | None,
) -> CuratedDraft | None:
    """One whole typed replacement or explicit clear; even an identical edit advances epoch."""
    if (
        not _valid_draft(state, organization_id)
        or not faq._counter(expected_epoch, 0)
        or expected_epoch != state.source_epoch
        or expected_epoch == faq.MAX_COUNTER
        or (facts is not None and source_fingerprint(facts) is None)
    ):
        return None
    return replace(state, source_epoch=expected_epoch + 1, facts=facts, active=None, pinned_proposer=None)


def pin_preview(
    state: CuratedDraft,
    *,
    organization_id: UUID,
    expected_epoch: int,
    expected_preview_revision: int,
    proposal_id: UUID,
    proposer_binding: ProposerBinding,
    latest_version: int,
    created_at: datetime,
    decision_deadline: datetime,
    expires_at: datetime,
) -> CuratedDraft | None:
    """Pin a fresh server-generated proposal ID to the exact current typed facts."""
    if not (
        _valid_draft(state, organization_id)
        and faq._counter(expected_epoch, 0)
        and expected_epoch == state.source_epoch
        and faq._counter(expected_preview_revision, 0)
        and expected_preview_revision == state.preview_revision < faq.MAX_COUNTER
        and faq._counter(latest_version, 0)
        and latest_version < faq.MAX_COUNTER
        and faq._identity(proposal_id)
        and _valid_proposer(proposer_binding)
        and proposer_binding.organization_id == organization_id
        and (state.active is None or state.active.proposal_id != proposal_id)
    ):
        return None
    source, content = source_fingerprint(state.facts), faq.reviewed_content_digest(state.facts)
    created, deadline, expiry = map(faq._utc, (created_at, decision_deadline, expires_at))
    if (
        source is None
        or content is None
        or created is None
        or deadline is None
        or expiry is None
        or not created < deadline <= expiry
        or deadline - created > review.MAX_DECISION_LIFETIME
        or expiry - created > faq.MAX_REVIEW_LIFETIME
    ):
        return None
    revision = expected_preview_revision + 1
    pin = review.PinnedReview(
        organization_id,
        proposal_id,
        revision,
        proposer_binding.user_id,
        latest_version,
        latest_version + 1,
        expected_epoch,
        source,
        content,
        created,
        deadline,
        expiry,
    )
    return replace(state, preview_revision=revision, active=pin, pinned_proposer=proposer_binding)


def _exact_pin(
    state: CuratedDraft,
    organization_id: UUID,
    proposal_id: UUID,
    revision: int,
    digest: str,
) -> review.PinnedReview | None:
    if (
        not _valid_draft(state, organization_id)
        or not faq._identity(proposal_id)
        or not faq._counter(revision, 1)
        or not faq._fingerprint(digest)
        or state.active is None
    ):
        return None
    pin = state.active
    if (
        pin.organization_id != organization_id
        or pin.proposal_id != proposal_id
        or not faq._counter(pin.proposal_revision, 1)
        or pin.proposal_revision != revision
        or state.preview_revision != revision
        or not faq._counter(pin.source_epoch, 0)
        or pin.source_epoch != state.source_epoch
        or not faq._fingerprint(pin.content_digest)
        or not compare_digest(pin.content_digest, digest)
    ):
        return None
    return pin


def withdraw_preview(
    state: CuratedDraft,
    *,
    organization_id: UUID,
    proposal_id: UUID,
    revision: int,
    digest: str,
) -> CuratedDraft | None:
    """Withdraw only this exact preview. This does not rewrite published history."""
    if _exact_pin(state, organization_id, proposal_id, revision, digest) is None:
        return None
    return replace(state, active=None, pinned_proposer=None)


def prepare_and_consume_preview(
    state: CuratedDraft,
    *,
    organization_id: UUID,
    proposal_id: UUID,
    revision: int,
    digest: str,
    latest_version: int,
    proposer: review.ScopedActor,
    current_proposer_binding: ProposerBinding | None,
    approver: review.ScopedActor,
    current_reviewer: grants.CurrentReviewer | None,
    reviewer_decision: grants.PinnedReviewerDecision | None,
    now: datetime,
) -> tuple[CuratedDraft, review.PreparedPublication] | None:
    """Only model a consumption; caller must verify durable authority and commit both outputs."""
    pin = _exact_pin(state, organization_id, proposal_id, revision, digest)
    source = source_fingerprint(state.facts) if pin is not None else None
    if pin is None or source is None or state.facts is None:
        return None
    if (
        not _valid_proposer(current_proposer_binding)
        or current_proposer_binding != state.pinned_proposer
        or current_proposer_binding.organization_id != organization_id
        or current_proposer_binding.user_id != pin.proposer_id
    ):
        return None
    if not grants.reviewer_decision_is_current(
        reviewer_decision,
        expected=grants.ReviewScope(organization_id, proposal_id, revision, digest),
        current=current_reviewer,
    ):
        return None
    assert current_reviewer is not None  # validated trusted shape and binding above.
    if type(approver) is not review.ScopedActor or approver.user_id != current_reviewer.binding.user_id:
        return None
    result = review.prepare_two_person_publication(
        pin,
        current=review.CurrentReviewState(
            organization_id, proposal_id, revision, latest_version, state.source_epoch, source, state.facts
        ),
        proposer=proposer,
        approver=approver,
        now=now,
    )
    return (replace(state, active=None, pinned_proposer=None), result) if result is not None else None

"""Offline review decision only. No authorization, persistence, worker or route.

All records must come from a trusted server adapter. In a future implementation,
re-read and compare every input inside the tenant lock before appending,
auditing and consuming the proposal. Re-running this helper consumes nothing.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from hmac import compare_digest
from uuid import UUID

from . import phone_faq
from . import phone_faq_publication as faq

MAX_DECISION_LIFETIME = timedelta(minutes=15)


@dataclass(frozen=True)
class PinnedReview:
    organization_id: UUID
    proposal_id: UUID
    proposal_revision: int
    proposer_id: UUID
    previous_version: int
    next_version: int
    source_epoch: int
    source_fingerprint: str
    content_digest: str
    created_at: datetime
    decision_deadline: datetime
    expires_at: datetime
    schema_version: int = faq.CONTENT_SCHEMA_VERSION


@dataclass(frozen=True)
class CurrentReviewState:
    organization_id: UUID
    active_proposal_id: UUID
    active_proposal_revision: int
    latest_version: int  # Includes revocations; zero means no previous head.
    source_epoch: int
    source_fingerprint: str
    facts: phone_faq.PublishedFacts


@dataclass(frozen=True)
class ScopedActor:
    organization_id: UUID
    user_id: UUID
    active: bool
    may_propose: bool
    may_approve: bool


@dataclass(frozen=True)
class PreparedPublication:
    candidate: faq.Publication
    proposed_review: PinnedReview
    proposer: ScopedActor
    approver: ScopedActor


def prepare_two_person_publication(
    proposal: PinnedReview | None,
    *,
    current: CurrentReviewState,
    proposer: ScopedActor,
    approver: ScopedActor,
    now: datetime,
) -> PreparedPublication | None:
    """Return an in-memory candidate only, for a later locked recheck."""
    if (
        type(proposal) is not PinnedReview
        or type(current) is not CurrentReviewState
        or type(proposer) is not ScopedActor
        or type(approver) is not ScopedActor
    ):
        return None
    identities = (
        proposal.organization_id,
        current.organization_id,
        proposer.organization_id,
        approver.organization_id,
        proposal.proposal_id,
        current.active_proposal_id,
        proposal.proposer_id,
        proposer.user_id,
        approver.user_id,
    )
    if not all(faq._identity(identity) for identity in identities) or not (
        proposal.organization_id == current.organization_id == proposer.organization_id == approver.organization_id
        and proposal.proposal_id == current.active_proposal_id
        and proposal.proposer_id == proposer.user_id != approver.user_id
        and proposer.active is True
        and approver.active is True
        and proposer.may_propose is True
        and approver.may_approve is True
    ):
        return None
    if not (
        faq._counter(proposal.proposal_revision, 1)
        and faq._counter(current.active_proposal_revision, 1)
        and proposal.proposal_revision == current.active_proposal_revision
        and faq._counter(proposal.previous_version, 0)
        and faq._counter(current.latest_version, 0)
        and proposal.previous_version == current.latest_version
        and faq._counter(proposal.next_version, 1)
        and proposal.next_version == current.latest_version + 1
        and faq._counter(proposal.source_epoch, 0)
        and faq._counter(current.source_epoch, 0)
        and proposal.source_epoch == current.source_epoch
        and faq._fingerprint(proposal.source_fingerprint)
        and faq._fingerprint(current.source_fingerprint)
        and compare_digest(proposal.source_fingerprint, current.source_fingerprint)
        and faq._fingerprint(proposal.content_digest)
    ):
        return None
    created, decision, deadline, expiry = map(
        faq._utc, (proposal.created_at, now, proposal.decision_deadline, proposal.expires_at)
    )
    if (
        created is None
        or decision is None
        or deadline is None
        or expiry is None
        or not created <= decision < deadline <= expiry
        or deadline - created > MAX_DECISION_LIFETIME
        or expiry - created > faq.MAX_REVIEW_LIFETIME
    ):
        return None
    digest = faq.reviewed_content_digest(current.facts, schema_version=proposal.schema_version)
    if digest is None or not compare_digest(digest, proposal.content_digest):
        return None
    return PreparedPublication(
        candidate=faq.Publication(
            organization_id=proposal.organization_id,
            version=proposal.next_version,
            source_epoch=proposal.source_epoch,
            source_fingerprint=proposal.source_fingerprint,
            reviewed_content_digest=digest,
            status=faq.PublicationStatus.PUBLISHED,
            reviewed_by=approver.user_id,
            reviewed_at=decision,
            expires_at=expiry,
            facts=current.facts,
            schema_version=proposal.schema_version,
        ),
        proposed_review=proposal,
        proposer=proposer,
        approver=approver,
    )

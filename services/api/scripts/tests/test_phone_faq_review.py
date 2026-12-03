"""Fictional pure review checks. No database, media or provider."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from app.voice.phone_faq import PublishedFacts
from app.voice.phone_faq_publication import MAX_COUNTER, PublicationHead, reviewed_content_digest, verify_publication
from app.voice.phone_faq_review import CurrentReviewState, PinnedReview, ScopedActor, prepare_two_person_publication

ORG, A, B, PROPOSAL, OTHER = (UUID(int=i) for i in range(1, 6))
NOW = datetime(2026, 1, 1, tzinfo=UTC)
FACTS = PublishedFacts(timezone="Europe/London", phone="+440000000001")
DIGEST = reviewed_content_digest(FACTS)
assert DIGEST is not None

PIN = PinnedReview(
    ORG,
    PROPOSAL,
    2,
    A,
    0,
    1,
    3,
    "a" * 64,
    DIGEST,
    NOW - timedelta(minutes=2),
    NOW + timedelta(minutes=2),
    NOW + timedelta(days=1),
)
STATE = CurrentReviewState(ORG, PROPOSAL, 2, 0, 3, "a" * 64, FACTS)
PROPOSER = ScopedActor(ORG, A, True, True, False)
APPROVER = ScopedActor(ORG, B, True, False, True)


def assess(proposal=PIN, *, current=STATE, proposer=PROPOSER, approver=APPROVER, now=NOW):
    return prepare_two_person_publication(proposal, current=current, proposer=proposer, approver=approver, now=now)


@pytest.mark.parametrize("previous", [0, 7])
def test_append_candidate_at_exact_next_version_for_first_and_later_heads(previous):
    current = replace(STATE, latest_version=previous)
    proposal = replace(PIN, previous_version=previous, next_version=previous + 1)
    outcome = assess(proposal, current=current)
    assert outcome is not None and outcome == assess(proposal, current=current)
    record = outcome.candidate
    assert record.reviewed_by == B and record.reviewed_at == NOW and record.expires_at == PIN.expires_at
    assert record.version == previous + 1
    head = PublicationHead(ORG, previous + 1, 3, "a" * 64, DIGEST)
    assert verify_publication(record, expected=head, now=NOW) is FACTS
    assert verify_publication(record, expected=head, now=PIN.expires_at) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"organization_id": OTHER},
        {"user_id": A},
        {"user_id": UUID(int=0)},
        {"active": False},
        {"may_approve": False},
        {"may_approve": 1},
    ],
)
def test_reject_untrusted_or_same_reviewer(changes):
    assert assess(approver=replace(APPROVER, **changes)) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"organization_id": OTHER},
        {"user_id": B},
        {"active": False},
        {"may_propose": False},
    ],
)
def test_reject_missing_proposer_authority(changes):
    assert assess(proposer=replace(PROPOSER, **changes)) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"organization_id": OTHER},
        {"active_proposal_id": OTHER},
        {"active_proposal_revision": 3},
        {"latest_version": 1},
        {"latest_version": False},
        {"source_epoch": 5},
        {"source_fingerprint": "b" * 64},
        {"facts": replace(FACTS, phone="+440000000002")},
        {"facts": replace(FACTS, timezone="Not/A/Timezone")},
    ],
)
def test_reject_changed_state_even_with_same_value_after_source_epoch_changes(changes):
    assert assess(current=replace(STATE, **changes)) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"next_version": 2},
        {"next_version": True},
        {"previous_version": False},
        {"proposal_revision": 0},
        {"content_digest": "b" * 64},
        {"schema_version": True},
        {"decision_deadline": NOW + timedelta(minutes=20)},
        {"decision_deadline": NOW + timedelta(days=2)},
        {"expires_at": NOW + timedelta(days=31)},
        {"created_at": NOW + timedelta(seconds=1)},
        {"created_at": NOW.replace(tzinfo=None)},
    ],
)
def test_reject_bad_pins(changes):
    assert assess(replace(PIN, **changes)) is None


def test_fail_closed_at_deadline_and_on_counter_overflow():
    assert assess() is not None
    assert assess(now=PIN.decision_deadline - timedelta(microseconds=1)) is not None
    assert assess(now=PIN.decision_deadline) is None
    assert assess(now=NOW.replace(tzinfo=None)) is None
    assert assess(None) is None
    over = replace(PIN, previous_version=MAX_COUNTER, next_version=MAX_COUNTER + 1)
    assert assess(over, current=replace(STATE, latest_version=MAX_COUNTER)) is None

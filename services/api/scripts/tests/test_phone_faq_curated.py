"""Fictional curated source and reviewer-generation checks; no DB or side effects."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from app.voice import phone_faq as faq
from app.voice import phone_faq_curated as curated
from app.voice import phone_faq_publication as publication
from app.voice import phone_faq_review as review
from app.voice import phone_faq_reviewer_grant as grants

ORG, OWNER, REVIEWER, PIN_ID, MEMBER_ID, GRANT_ID, SESSION_ID, OTHER = (UUID(int=n) for n in range(1, 9))
NOW = datetime(2026, 1, 1, tzinfo=UTC)
A = faq.PublishedFacts(timezone="Europe/London", phone="+440000000001")
B = faq.PublishedFacts(timezone="Europe/London", phone="+440000000002")
PROPOSER = review.ScopedActor(ORG, OWNER, True, True, False)
APPROVER = review.ScopedActor(ORG, REVIEWER, True, False, True)
BINDING = grants.ReviewerBinding(ORG, REVIEWER, MEMBER_ID, 1, GRANT_ID, 1, SESSION_ID, 1)
CURRENT = grants.CurrentReviewer(BINDING, True, True, True, True)
OWNER_BINDING = curated.ProposerBinding(ORG, OWNER, UUID(int=101), 1, UUID(int=102), 1)


def edit(state, facts, *, epoch=None, organization=ORG):
    return curated.replace_source(
        state, organization_id=organization, expected_epoch=state.source_epoch if epoch is None else epoch, facts=facts
    )


def preview(state, *, proposal=PIN_ID, **kwargs):
    params = dict(
        organization_id=ORG,
        expected_epoch=state.source_epoch,
        expected_preview_revision=state.preview_revision,
        proposal_id=proposal,
        proposer_binding=OWNER_BINDING,
        latest_version=0,
        created_at=NOW,
        decision_deadline=NOW + timedelta(minutes=10),
        expires_at=NOW + timedelta(days=1),
    )
    return curated.pin_preview(state, **(params | kwargs))


def decision(pin, binding=BINDING):
    return grants.PinnedReviewerDecision(
        binding, grants.ReviewScope(pin.organization_id, pin.proposal_id, pin.proposal_revision, pin.content_digest)
    )


def consume(state, pin, **kwargs):
    params = dict(
        organization_id=ORG,
        proposal_id=pin.proposal_id,
        revision=pin.proposal_revision,
        digest=pin.content_digest,
        latest_version=0,
        proposer=PROPOSER,
        current_proposer_binding=OWNER_BINDING,
        approver=APPROVER,
        current_reviewer=CURRENT,
        reviewer_decision=decision(pin),
        now=NOW,
    )
    return curated.prepare_and_consume_preview(state, **(params | kwargs))


@pytest.fixture
def draft():
    source = edit(curated.CuratedDraft(ORG), A)
    result = preview(source)
    assert result is not None and result.active is not None
    return result


def test_explicit_curated_only_no_initial_inference():
    state = curated.CuratedDraft(ORG)
    assert preview(state) is None
    assert edit(state, {"phone": "+440000000004"}) is None
    assert edit(state, replace(A, timezone="not/a/timezone")) is None
    assert edit(state, A, organization=OTHER) is None
    assert edit(state, A, epoch=False) is None
    assert edit(replace(state, source_epoch=publication.MAX_COUNTER), A) is None


def test_source_return_to_same_digest_never_revives_old_review(draft):
    pin = draft.active
    after_b = edit(draft, B)
    after_a = edit(after_b, A)
    assert (after_b.source_epoch, after_a.source_epoch, after_a.active) == (2, 3, None)
    assert curated.source_fingerprint(after_a.facts) == pin.source_fingerprint
    assert consume(after_a, pin) is None
    assert consume(replace(after_a, active=pin, pinned_proposer=OWNER_BINDING), pin) is None
    assert edit(after_a, None, epoch=1) is None
    newer = preview(after_a)
    assert newer.active.proposal_id == pin.proposal_id
    assert newer.active.proposal_revision != pin.proposal_revision
    assert consume(newer, pin) is None
    assert consume(newer, newer.active) is not None


def test_clear_invalidates_review_publication_and_requires_recreate(draft):
    _, candidate = consume(draft, draft.active)
    cleared = edit(draft, None)
    assert cleared.source_epoch == 2 and cleared.facts is None and cleared.active is None
    assert preview(cleared) is None and consume(cleared, draft.active) is None
    restored = edit(cleared, A)
    assert restored.source_epoch == 3
    head = publication.PublicationHead(
        ORG, 1, restored.source_epoch, curated.source_fingerprint(A), candidate.candidate.reviewed_content_digest
    )
    assert publication.verify_publication(candidate.candidate, expected=head, now=NOW) is None
    assert consume(restored, draft.active) is None


def test_newer_preview_or_withdrawal_never_consumes_stale_pin(draft):
    old = draft.active
    assert preview(draft, expected_preview_revision=0, proposal=OTHER) is None
    newer = preview(draft, proposal=OTHER)
    assert newer.preview_revision == 2 and consume(newer, old) is None
    assert (
        curated.withdraw_preview(
            newer, organization_id=ORG, proposal_id=old.proposal_id, revision=1, digest=old.content_digest
        )
        is None
    )
    withdrawn = curated.withdraw_preview(
        newer, organization_id=ORG, proposal_id=OTHER, revision=2, digest=newer.active.content_digest
    )
    assert withdrawn.active is None and consume(withdrawn, newer.active) is None
    assert preview(withdrawn).preview_revision == 3


def test_consumption_requires_exact_displayed_decision_and_does_not_replay(draft):
    pin = draft.active
    assert consume(draft, pin, reviewer_decision=None) is None
    assert consume(draft, pin, digest="a" * 64) is None
    assert consume(draft, pin, organization_id=OTHER) is None
    assert consume(draft, pin, latest_version=1) is None
    assert consume(draft, pin, now=pin.decision_deadline) is None
    assert consume(draft, pin, approver=replace(APPROVER, user_id=OTHER)) is None
    assert consume(draft, pin, proposer=replace(PROPOSER, active=False)) is None
    after, prepared = consume(draft, pin)
    assert prepared.candidate.facts == A and prepared.candidate.reviewed_by == REVIEWER
    assert after.active is None and after.preview_revision == draft.preview_revision
    assert consume(after, pin) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"organization_id": OTHER},
        {"user_id": OWNER},
        {"membership_id": OTHER},
        {"membership_generation": 2},
        {"grant_id": OTHER},
        {"grant_generation": 2},
        {"session_id": OTHER},
        {"session_generation": 2},
        {"grant_generation": True},
        {"grant_generation": 0},
        {"grant_generation": publication.MAX_COUNTER + 1},
    ],
)
def test_decision_cannot_survive_rejoin_regrant_or_new_session(draft, changes):
    pin = draft.active
    authority = replace(CURRENT, binding=replace(BINDING, **changes))
    assert consume(draft, pin, current_reviewer=authority) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"account_active": False},
        {"session_active": False},
        {"eligible": False},
        {"grant_active": False},
        {"grant_active": 1},
        {"session_active": "active"},
    ],
)
def test_no_implicit_reviewer_grant_or_truthy_auth(draft, changes):
    assert consume(draft, draft.active, current_reviewer=replace(CURRENT, **changes)) is None


def test_reviewer_scope_cannot_be_miscomposed_or_forged_with_bad_matching_shape(draft):
    pin = draft.active
    approved = decision(pin)
    for changes in (
        {"organization_id": OTHER},
        {"proposal_id": OTHER},
        {"proposal_revision": 2},
        {"proposal_revision": True},
        {"content_digest": "b" * 64},
    ):
        assert (
            consume(draft, pin, reviewer_decision=replace(approved, scope=replace(approved.scope, **changes))) is None
        )
    malformed = replace(BINDING, session_generation=True)
    assert not grants.reviewer_decision_is_current(
        decision(pin, malformed), current=replace(CURRENT, binding=malformed), expected=approved.scope
    )
    assert not grants.reviewer_decision_is_current(approved, current=None, expected=approved.scope)


@pytest.mark.parametrize(
    "changes",
    [
        {"membership_id": OTHER},
        {"membership_generation": 2},
        {"session_id": OTHER},
        {"session_generation": 2},
        {"organization_id": OTHER},
        {"user_id": REVIEWER},
    ],
)
def test_proposer_authority_rejoin_or_relogin_requires_a_new_preview(draft, changes):
    assert consume(draft, draft.active, current_proposer_binding=replace(OWNER_BINDING, **changes)) is None
    assert consume(draft, draft.active, current_proposer_binding=None) is None


def test_identical_replace_or_clear_advances_epoch_without_a_live_preview(draft):
    identical = edit(draft, A)
    assert identical.source_epoch == draft.source_epoch + 1 and identical.active is None
    assert consume(identical, draft.active) is None
    cleared = edit(identical, None)
    cleared_again = edit(cleared, None)
    assert cleared_again.source_epoch == cleared.source_epoch + 1 and cleared_again.active is None
    assert curated.source_fingerprint(cleared_again.facts) is None


def test_two_evaluations_of_old_snapshot_do_not_prove_durable_consumption(draft):
    first = consume(draft, draft.active)
    assert first is not None and consume(draft, draft.active) == first
    new_state, _ = first
    assert consume(new_state, draft.active) is None

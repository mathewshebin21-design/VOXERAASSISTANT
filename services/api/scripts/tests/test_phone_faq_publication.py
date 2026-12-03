"""Pure synthetic current-publication checks; no DB, provider or business data."""

from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, time, timedelta
from uuid import UUID

import pytest

from app.voice.phone_faq import Currency, Hours, PublishedAddress, PublishedFacts, PublishedPrice, PublishedService
from app.voice.phone_faq_publication import (
    MAX_COUNTER,
    MAX_REVIEW_LIFETIME,
    Publication,
    PublicationHead,
    PublicationStatus,
    reviewed_content_digest,
    verify_publication,
)

ORG, REVIEWER, OTHER = UUID(int=101), UUID(int=102), UUID(int=103)
FINGERPRINT = "a" * 64
NOW = datetime(2026, 1, 3, tzinfo=UTC)
FACTS = PublishedFacts(
    timezone="Asia/Kolkata",
    regular_hours=(Hours(0, ((time(9), time(17)),)),),
    address=PublishedAddress("12", "Example Street", "Example Town", "123456"),
    services=(PublishedService("Example service", PublishedPrice(500, Currency.INR)),),
)
DIGEST = reviewed_content_digest(FACTS)
HEAD = PublicationHead(
    ORG, latest_version=2, source_epoch=9, source_fingerprint=FINGERPRINT, reviewed_content_digest=DIGEST
)
RECORD = Publication(
    organization_id=ORG,
    version=HEAD.latest_version,
    source_epoch=HEAD.source_epoch,
    source_fingerprint=FINGERPRINT,
    reviewed_content_digest=DIGEST,
    status=PublicationStatus.PUBLISHED,
    reviewed_by=REVIEWER,
    reviewed_at=NOW - timedelta(days=1),
    expires_at=NOW + timedelta(days=1),
    facts=FACTS,
)


def verify(record=RECORD, *, expected=HEAD, now=NOW):
    return verify_publication(record, expected=expected, now=now)


def test_exact_current_reviewed_payload_passes_and_is_frozen():
    assert DIGEST == "48012052f3d763784e8cbdd727fad2477f42a76c286c257e77a18a898cc4e842"
    assert verify() is FACTS
    with pytest.raises(FrozenInstanceError):
        RECORD.version = 3
    with pytest.raises(FrozenInstanceError):
        FACTS.services[0].label = "Unapproved update"


def test_revoked_stale_or_missing_newest_never_permits_older_valid_revision():
    newest = replace(HEAD, latest_version=3)
    older = replace(RECORD, version=1)
    assert verify(older, expected=replace(HEAD, latest_version=1)) is FACTS
    assert verify(None, expected=newest) is None
    assert verify(RECORD, expected=newest) is None
    assert verify(replace(RECORD, version=3, status=PublicationStatus.REVOKED), expected=newest) is None
    assert verify(replace(RECORD, version=3, source_epoch=8), expected=newest) is None
    assert verify(older, expected=newest) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"organization_id": OTHER},
        {"organization_id": UUID(int=0)},
        {"organization_id": str(ORG)},
        {"source_epoch": -1},
        {"source_epoch": False},
        {"source_epoch": MAX_COUNTER + 1},
        {"source_fingerprint": "b" * 64},
        {"source_fingerprint": "A" * 64},
        {"source_fingerprint": FINGERPRINT + "\n"},
        {"source_fingerprint": b"a" * 64},
        {"reviewed_content_digest": FINGERPRINT},
        {"reviewed_content_digest": None},
        {"reviewed_content_digest": "B" * 64},
        {"version": 0},
        {"version": True},
        {"version": MAX_COUNTER + 1},
        {"status": "published"},
        {"schema_version": True},
        {"schema_version": 2},
        {"reviewed_by": None},
        {"reviewed_by": UUID(int=0)},
        {"reviewed_by": str(REVIEWER)},
    ],
)
def test_invalid_record_identity_or_schema_fails_closed(changes):
    assert verify(replace(RECORD, **changes)) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"organization_id": OTHER},
        {"organization_id": str(ORG)},
        {"source_epoch": 10},
        {"source_epoch": False},
        {"source_fingerprint": "b" * 64},
        {"reviewed_content_digest": None},
        {"reviewed_content_digest": FINGERPRINT},
        {"latest_version": 3},
        {"latest_version": True},
    ],
)
def test_unmatched_or_malformed_trusted_head_fails_closed(changes):
    assert verify(expected=replace(HEAD, **changes)) is None


def test_only_typed_records_can_be_supplied():
    assert verify({"version": 2}) is None
    assert verify(expected={"latest_version": 2}) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"reviewed_at": None},
        {"reviewed_at": NOW + timedelta(seconds=1)},
        {"reviewed_at": NOW.replace(tzinfo=None)},
        {"expires_at": None},
        {"expires_at": NOW},
        {"expires_at": NOW - timedelta(seconds=1)},
        {"expires_at": NOW.replace(tzinfo=None)},
        {"expires_at": NOW + MAX_REVIEW_LIFETIME},
    ],
)
def test_unreviewed_expired_naive_or_excessively_long_lived_records_fail(changes):
    assert verify(replace(RECORD, **changes)) is None


def test_review_time_and_lifetime_boundaries():
    fresh = replace(RECORD, reviewed_at=NOW, expires_at=NOW + MAX_REVIEW_LIFETIME)
    assert verify(fresh) is FACTS
    assert verify(now=NOW.replace(tzinfo=None)) is None
    assert verify(now="2026-01-03") is None


@pytest.mark.parametrize(
    "facts",
    [
        None,
        {"timezone": "Asia/Kolkata"},
        PublishedFacts(timezone="Asia/Kolkata"),
        replace(FACTS, timezone="invalid-zone"),
        replace(FACTS, phone=22222222),
        replace(FACTS, phone="not a published phone"),
        replace(FACTS, address=PublishedAddress("12", "Example\ntext", "Example Town", "123456")),
        replace(FACTS, regular_hours=[Hours(0, ())]),
        replace(FACTS, regular_hours=(Hours(0, ()), Hours(0, ()))),
        replace(FACTS, regular_hours=(Hours(0, ()), Hours(1, ((time(9),),)))),
        replace(FACTS, services=(PublishedService("EXAMPLE SERVICE"), PublishedService("example service"))),
        replace(FACTS, services=(PublishedService("Example service", PublishedPrice(True, Currency.INR)),)),
    ],
)
def test_malformed_fact_shapes_cannot_return_partial_data(facts):
    assert verify(replace(RECORD, facts=facts)) is None


@pytest.mark.parametrize(
    "swapped",
    [
        replace(FACTS, timezone="Europe/London"),
        replace(FACTS, phone="+441632960123"),
        replace(FACTS, address=PublishedAddress("13", "Example Street", "Example Town", "123456")),
        replace(FACTS, regular_hours=(Hours(0, ((time(9), time(18)),)),)),
        replace(FACTS, regular_hours=(Hours(0, ()),)),
        replace(FACTS, services=(PublishedService("Different service", PublishedPrice(500, Currency.INR)),)),
        replace(FACTS, services=(PublishedService("Example service", PublishedPrice(501, Currency.INR)),)),
        replace(FACTS, services=(PublishedService("Example service", PublishedPrice(500, Currency.GBP)),)),
        replace(FACTS, services=(PublishedService("Example service"),)),
    ],
)
def test_valid_shape_content_swap_refuses_old_digest_and_rehashing_does_not_replace_trusted_head(swapped):
    recomputed = reviewed_content_digest(swapped)
    assert recomputed is not None and recomputed != DIGEST
    assert verify(replace(RECORD, facts=swapped)) is None
    assert verify(replace(RECORD, facts=swapped, reviewed_content_digest=recomputed)) is None


def test_canonical_payload_orders_weekdays_but_preserves_caller_facing_service_order():
    hours = (Hours(6, ()), Hours(0, ((time(9), time(17)),)))
    services = (*FACTS.services, PublishedService("Another example"))
    facts = replace(FACTS, regular_hours=hours, services=services)
    original = reviewed_content_digest(facts)
    assert original is not None
    assert reviewed_content_digest(replace(facts, regular_hours=tuple(reversed(hours)))) == original
    assert reviewed_content_digest(replace(facts, services=tuple(reversed(services)))) != original
    assert reviewed_content_digest(facts, schema_version=2) is None
    assert reviewed_content_digest(facts, schema_version=True) is None

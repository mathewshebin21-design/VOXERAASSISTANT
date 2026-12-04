"""Unwired, pure verification of an already reviewed phone FAQ publication.

A trusted adapter must consistently read the actual latest tenant head, its
immutable reviewed-content digest, and current source identity. The digest is
not authentication; never construct the expectation from caller/request data
or query for the latest *valid* row. Neither publishing, authentication,
persistence, provider access nor a trusted fact loader exists here.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from hmac import compare_digest
from uuid import UUID

from . import phone_faq

MAX_COUNTER = (1 << 63) - 1
# Prototype ceiling for review freshness, not a storage-retention policy.
MAX_REVIEW_LIFETIME = timedelta(days=30)
FINGERPRINT = re.compile(r"[0-9a-f]{64}\Z")
CONTENT_SCHEMA_VERSION = 1


class PublicationStatus(StrEnum):
    PUBLISHED = "published"
    REVOKED = "revoked"


@dataclass(frozen=True)
class PublicationHead:
    organization_id: UUID
    latest_version: int
    source_epoch: int
    source_fingerprint: str
    reviewed_content_digest: str | None


@dataclass(frozen=True)
class Publication:
    organization_id: UUID
    version: int
    source_epoch: int
    source_fingerprint: str
    reviewed_content_digest: str | None
    status: PublicationStatus
    reviewed_by: UUID | None
    reviewed_at: datetime | None
    expires_at: datetime | None
    facts: phone_faq.PublishedFacts | None
    schema_version: int = CONTENT_SCHEMA_VERSION


def _counter(value: int, minimum: int) -> bool:
    return type(value) is int and minimum <= value <= MAX_COUNTER


def _identity(value: UUID | None) -> bool:
    return isinstance(value, UUID) and value.int != 0


def _fingerprint(value: str | None) -> bool:
    return isinstance(value, str) and len(value) == 64 and FINGERPRINT.fullmatch(value) is not None


def _utc(value: datetime | None) -> datetime | None:
    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    try:
        return value.astimezone(UTC) if value.utcoffset() is not None else None
    except (OverflowError, TypeError, ValueError):
        return None


def _valid_facts(facts: phone_faq.PublishedFacts | None) -> bool:
    # Reuse the renderer's structural bounds, never as evidence of approval.
    if type(facts) is not phone_faq.PublishedFacts or phone_faq._zone(facts.timezone) is None:
        return False
    if facts.address is not None and phone_faq._public_address(facts.address) is None:
        return False
    if facts.phone is not None and (
        not isinstance(facts.phone, str) or phone_faq.CONTACT_PATTERN.fullmatch(facts.phone) is None
    ):
        return False
    if not isinstance(facts.regular_hours, tuple) or not isinstance(facts.services, tuple):
        return False
    if facts.regular_hours:
        first = facts.regular_hours[0]
        if not isinstance(first, phone_faq.Hours) or type(first.weekday) is not int or not 0 <= first.weekday < 7:
            return False
        if phone_faq._hours(facts, first.weekday) is None:  # Checks the entire supplied schedule, not just one day.
            return False
    if facts.services:
        services = phone_faq._services(facts)
        if not services or len({phone_faq._clean(label) for label, _ in services}) != len(services):
            return False
    return bool(facts.address or facts.phone or facts.regular_hours or facts.services)


def canonical_review_payload(
    facts: phone_faq.PublishedFacts | None, *, schema_version: int = CONTENT_SCHEMA_VERSION
) -> dict | None:
    """Build the identical bounded storage document used by the review digest."""
    if type(schema_version) is not int or schema_version != CONTENT_SCHEMA_VERSION or not _valid_facts(facts):
        return None
    assert facts is not None  # guaranteed by _valid_facts
    address = facts.address
    payload = {
        "kind": "voxera.phone-faq.reviewed-content",
        "schema_version": schema_version,
        "timezone": facts.timezone,
        "address": (
            {
                "street_number": address.street_number,
                "street": address.street,
                "locality": address.locality,
                "postal_code": address.postal_code,
            }
            if address is not None
            else None
        ),
        "phone": facts.phone,
        "regular_hours": [
            {
                "weekday": hours.weekday,
                "intervals": [
                    [start.isoformat(timespec="minutes"), end.isoformat(timespec="minutes")]
                    for start, end in hours.intervals
                ],
            }
            for hours in sorted(facts.regular_hours, key=lambda hours: hours.weekday)
        ],
        # Service order is caller-facing; keep the reviewed order.
        "services": [
            {
                "label": service.label,
                "price": (
                    {
                        "from_minor_units": service.price.from_minor_units,
                        "currency": service.price.currency.value,
                    }
                    if service.price is not None
                    else None
                ),
            }
            for service in facts.services
        ],
    }
    return payload


def reviewed_content_digest(
    facts: phone_faq.PublishedFacts | None, *, schema_version: int = CONTENT_SCHEMA_VERSION
) -> str | None:
    """Hash canonical typed public facts, without establishing review authority."""
    payload = canonical_review_payload(facts, schema_version=schema_version)
    if payload is None:
        return None
    canonical = json.dumps(payload, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode("ascii")).hexdigest()


def verify_publication(
    record: Publication | None,
    *,
    expected: PublicationHead,
    now: datetime,
) -> phone_faq.PublishedFacts | None:
    """Verify exactly one current head, or return unavailable without looking back."""
    if type(record) is not Publication or type(expected) is not PublicationHead:
        return None
    if (
        not _identity(record.organization_id)
        or not _identity(expected.organization_id)
        or record.organization_id != expected.organization_id
        or not _counter(record.version, 1)
        or not _counter(expected.latest_version, 1)
        or record.version != expected.latest_version
        or not _counter(record.source_epoch, 0)
        or not _counter(expected.source_epoch, 0)
        or record.source_epoch != expected.source_epoch
        or not _fingerprint(record.source_fingerprint)
        or not _fingerprint(expected.source_fingerprint)
        or not compare_digest(record.source_fingerprint, expected.source_fingerprint)
        or not isinstance(record.reviewed_content_digest, str)
        or not isinstance(expected.reviewed_content_digest, str)
        or not _fingerprint(record.reviewed_content_digest)
        or not _fingerprint(expected.reviewed_content_digest)
        or not compare_digest(record.reviewed_content_digest, expected.reviewed_content_digest)
        or type(record.schema_version) is not int
        or record.schema_version != CONTENT_SCHEMA_VERSION
        or record.status is not PublicationStatus.PUBLISHED
        or not _identity(record.reviewed_by)
    ):
        return None
    reviewed, current, expiry = _utc(record.reviewed_at), _utc(now), _utc(record.expires_at)
    if reviewed is None or current is None or expiry is None:
        return None
    if not reviewed <= current < expiry or expiry - reviewed > MAX_REVIEW_LIFETIME:
        return None
    actual = reviewed_content_digest(record.facts, schema_version=record.schema_version)
    return record.facts if actual is not None and compare_digest(actual, expected.reviewed_content_digest) else None

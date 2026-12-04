"""No-network reference fixture for fictional signed call usage.

The fixture's session and receipts stand in for trusted adapter inputs. This
does not authenticate any real source, touch PostgreSQL, or settle quota.
"""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from app.billing_provenance import TrustedUsageContext, UsageOrigin, derive_usage_event
from app.billing_provider_replay import raw_event_digest
from app.billing_synthetic_signature import SyntheticSignatureError, verify_synthetic_signature
from app.billing_usage import UsageEvent, UsageKind, UsageReplayConflict, reconcile_replay

_OPAQUE = re.compile(r"[a-zA-Z0-9_-]{8,64}\Z")


class FixtureRejected(ValueError):
    """A bounded rejection that never echoes the input envelope."""


@dataclass(frozen=True)
class FictionalSession:
    """The authenticated flag simulates a trusted adapter; it authenticates nothing."""

    organization_id: str
    session_id: str
    call_id: str
    authenticated: bool = False


@dataclass(frozen=True)
class FictionalCallReceipt:
    receipt_id: str
    organization_id: str
    session_id: str
    call_id: str
    channel: str
    outcome: str
    units: int
    occurred_at: datetime


@dataclass(frozen=True)
class AcceptedUsage:
    event: UsageEvent
    occurred_at: datetime
    body_digest: str


def _reject():
    raise FixtureRejected("Fictional usage receipt rejected")


def _unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            _reject()
        fields[key] = value
    return fields


def _utc(value):
    if type(value) is not datetime or value.utcoffset() is None:
        _reject()
    return value.astimezone(UTC)


def signed_fixture_usage(
    session: FictionalSession,
    receipts: tuple[FictionalCallReceipt, ...],
    *,
    raw_body: bytes,
    signed_at: int,
    signature: str,
    fixture_key: bytes,
    now: int,
) -> AcceptedUsage:
    """Bind a fictional completed call to the existing synthetic provenance helper."""
    if (
        type(session) is not FictionalSession
        or session.authenticated is not True
        or type(raw_body) is not bytes
        or not 0 < len(raw_body) <= 2048
    ):
        _reject()
    try:
        verify_synthetic_signature(
            raw_body=raw_body, timestamp=signed_at, signature_hex=signature, shared_secret=fixture_key, now=now
        )
        body = json.loads(raw_body, object_pairs_hook=_unique_fields)
    except (SyntheticSignatureError, UnicodeDecodeError, json.JSONDecodeError):
        raise FixtureRejected("Fictional usage receipt rejected") from None
    if type(body) is not dict or body.keys() != {"receipt_id", "kind", "units", "occurred_at"}:
        _reject()
    receipt_id = body["receipt_id"]
    if type(receipt_id) is not str or not _OPAQUE.fullmatch(receipt_id):
        _reject()
    matches = [
        row for row in receipts if row.organization_id == session.organization_id and row.receipt_id == receipt_id
    ]
    if len(matches) != 1:
        _reject()
    (receipt,) = matches
    if (
        (receipt.session_id, receipt.call_id) != (session.session_id, session.call_id)
        or receipt.channel != "simulated"
        or receipt.outcome != "completed"
        or type(receipt.units) is not int
        or receipt.units <= 0
        or body["kind"] != UsageKind.CALL_SECOND.value
        or type(body["units"]) is not int
        or body["units"] != receipt.units
        or type(body["occurred_at"]) is not str
        or len(body["occurred_at"]) > 40
    ):
        _reject()
    occurred_at = _utc(receipt.occurred_at)
    try:
        claimed_at = _utc(datetime.fromisoformat(body["occurred_at"]))
    except ValueError:
        raise FixtureRejected("Fictional usage receipt rejected") from None
    if claimed_at != occurred_at or occurred_at.timestamp() > min(signed_at, now):
        _reject()
    context = TrustedUsageContext(receipt.organization_id, "fake", UsageOrigin.SYNTHETIC_HARNESS, True)
    event = derive_usage_event(context, source_event_id=receipt_id, kind=UsageKind.CALL_SECOND, units=receipt.units)
    return AcceptedUsage(event, occurred_at, raw_event_digest(raw_body))


@dataclass(frozen=True)
class ReferenceProjection:
    """An immutable replay/report oracle; no path creates persisted state."""

    entries: tuple[AcceptedUsage, ...] = ()

    def observe(self, incoming: AcceptedUsage):
        for existing in self.entries:
            if existing.event.deduplication_key != incoming.event.deduplication_key:
                continue
            reconcile_replay(existing.event, incoming.event)
            if (existing.occurred_at, existing.body_digest) != (incoming.occurred_at, incoming.body_digest):
                raise UsageReplayConflict("Fictional receipt content changed on replay")
            return self
        return ReferenceProjection((*self.entries, incoming))

    def overview(self, organization_id, *, year, month):
        eligible = [
            row.event
            for row in self.entries
            if row.event.organization_id == organization_id
            and (row.occurred_at.year, row.occurred_at.month) == (year, month)
        ]
        return len(eligible), sum(event.units for event in eligible), sum(event.billable_units for event in eligible)

"""Isolated FAQ reader design. Not a production route or authorization adapter."""

import re
from datetime import time
from uuid import UUID

from app.voice import phone_faq as faq
from app.voice import phone_faq_publication as pub

# Execute as one statement, on a fresh READ COMMITTED snapshot. Caller-supplied
# identifiers must never choose the trusted tenant in a service adapter.
SELECT_CURRENT = """
SELECT head_org,latest_version,head_epoch,head_fingerprint,head_digest,
       revision_org,version,status,source_epoch,source_fingerprint,actor_id,
       reviewed_at,expires_at,reviewed_digest,facts,statement_timestamp()
FROM public.fixture_current_faq
WHERE head_org=%s
"""
_MINUTE = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def _fields(obj, *keys):
    if type(obj) is not dict or set(obj) != set(keys):
        raise ValueError("unexpected FAQ schema")
    return obj


def _short(obj, bound):
    if type(obj) is not str or len(obj) > bound:
        raise ValueError("unexpected FAQ text")
    return obj


def _list(obj, bound):
    if type(obj) is not list or len(obj) > bound:
        raise ValueError("unexpected FAQ list")
    return obj


def _time(obj):
    if type(obj) is not str or not _MINUTE.fullmatch(obj):
        raise ValueError("unexpected FAQ clock")
    return time.fromisoformat(obj)


def decode_v1(obj):
    """Decode exactly the canonical public fact structure, not raw business rows."""
    o = _fields(obj, "kind", "schema_version", "timezone", "address", "phone", "regular_hours", "services")
    if o["kind"] != "voxera.phone-faq.reviewed-content" or type(o["schema_version"]) is not int:
        raise ValueError("unexpected FAQ type")
    if o["schema_version"] != pub.CONTENT_SCHEMA_VERSION:
        raise ValueError("unsupported FAQ codec")
    address = None
    if o["address"] is not None:
        a = _fields(o["address"], "street_number", "street", "locality", "postal_code")
        address = faq.PublishedAddress(
            *(_short(a[key], 120) for key in ("street_number", "street", "locality", "postal_code"))
        )
    hours = []
    for item in _list(o["regular_hours"], 7):
        h = _fields(item, "weekday", "intervals")
        if type(h["weekday"]) is not int:
            raise ValueError("unexpected FAQ day")
        pairs = []
        for pair in _list(h["intervals"], 8):
            start, end = _list(pair, 2)
            pairs.append((_time(start), _time(end)))
        hours.append(faq.Hours(h["weekday"], tuple(pairs)))
    services = []
    for item in _list(o["services"], faq.MAX_SERVICES):
        service = _fields(item, "label", "price")
        price = None
        if service["price"] is not None:
            payload = _fields(service["price"], "from_minor_units", "currency")
            if type(payload["from_minor_units"]) is not int or type(payload["currency"]) is not str:
                raise ValueError("unexpected FAQ price")
            price = faq.PublishedPrice(payload["from_minor_units"], faq.Currency(payload["currency"]))
        services.append(faq.PublishedService(_short(service["label"], 40), price))
    phone = None if o["phone"] is None else _short(o["phone"], 16)
    return faq.PublishedFacts(_short(o["timezone"], 64), tuple(hours), address, tuple(services), phone)


def _hash(value):
    if type(value) is not bytes or len(value) != 32:
        raise ValueError("unexpected FAQ digest")
    return value.hex()


def render_row(row, *, trusted_tenant, utterance):
    """Strict row to answer; no search for historical or alternate source data."""
    if type(trusted_tenant) is not UUID or trusted_tenant.int == 0 or type(row) is not tuple or len(row) != 16:
        return faq.UNKNOWN
    try:
        ho, hv, he, hs, hd, ro, rv, status, re_, rs, actor, at, expiry, rd, payload, now = row
        if ho != trusted_tenant or ro != trusted_tenant or status != pub.PublicationStatus.PUBLISHED.value:
            return faq.UNKNOWN
        head = pub.PublicationHead(ho, hv, he, _hash(hs), _hash(hd))
        record = pub.Publication(
            ro, rv, re_, _hash(rs), _hash(rd), pub.PublicationStatus.PUBLISHED, actor, at, expiry, decode_v1(payload)
        )
        facts = pub.verify_publication(record, expected=head, now=now)
        return faq.answer_faq(utterance, facts, now=now) if facts is not None else faq.UNKNOWN
    except (ValueError, TypeError, OverflowError):
        return faq.UNKNOWN


def read_fixture_turn(conn, *, trusted_tenant, utterance):
    """To be called only by a positively identified disposable reader runner."""
    if type(trusted_tenant) is not UUID or trusted_tenant.int == 0:
        return faq.UNKNOWN
    row = conn.execute(SELECT_CURRENT, (trusted_tenant,)).fetchone()
    return render_row(row, trusted_tenant=trusted_tenant, utterance=utterance)

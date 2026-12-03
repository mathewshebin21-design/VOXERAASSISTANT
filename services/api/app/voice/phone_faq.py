"""Unwired deterministic phone FAQ prototype.

Only a future reviewed publishing boundary may construct these explicit public
facts; this module does not promote raw profile fields, call transcripts, model
output, or unreviewed drafts to public facts. It makes no network or database
calls and performs no caller actions. Labels receive structural checks only:
this does not prove that a label is appropriate or approved, and the trusted
publisher is not built here. No real-call approval is implied.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
UNKNOWN = "I can't confirm that from the business information I have."
UNSUPPORTED = "I can only answer business FAQs on this call. I can't handle appointments, transfers, or messages."
ASK_HOURS = "Please ask for regular hours on a day, for example: What are your opening hours on Monday?"
MAX_INPUT = 180
MAX_REPLY = 320
MAX_SERVICES = 12
CONTACT_PATTERN = re.compile(r"\+[1-9][0-9]{7,14}\Z")


class Currency(StrEnum):
    GBP = "GBP"
    INR = "INR"


@dataclass(frozen=True)
class PublishedAddress:
    street_number: str
    street: str
    locality: str
    postal_code: str


@dataclass(frozen=True)
class PublishedPrice:
    """Non-negative minor units explicitly approved for public speech."""

    from_minor_units: int
    currency: Currency


@dataclass(frozen=True)
class PublishedService:
    label: str
    price: PublishedPrice | None = None


@dataclass(frozen=True)
class Hours:
    weekday: int  # Monday=0. A supplied empty tuple means explicitly closed.
    intervals: tuple[tuple[time, time], ...]


@dataclass(frozen=True)
class PublishedFacts:
    timezone: str
    regular_hours: tuple[Hours, ...] = ()  # missing weekday means unknown
    address: PublishedAddress | None = None
    services: tuple[PublishedService, ...] = ()
    phone: str | None = None


_MARKS = " '-."
_DAY = r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|today|tomorrow"
_HOURS = re.compile(
    rf"(?:hours|opening hours|what are your opening hours|when do you open|when do you close|"
    rf"what time do you open|what time do you close)(?: (?:on )?(?P<day>{_DAY}))?\Z"
)
_PRICE = re.compile(r"(?:how much is|what is the price of|price of) (?:a |an |the )?(?P<label>.+)\Z")
_ACTION = re.compile(
    r"(?:please )?(?:book (?:an? )?appointment|book me in|move (?:my|an) appointment|"
    r"cancel (?:my|an) appointment|check appointment availability|transfer (?:me|this call)|"
    r"put me through|(?:can you )?(?:take|save) a message|(?:can you )?call me back)"
    r"(?: please)?\Z"
)
_ADDRESS = frozenset({"address", "what is your address", "where are you", "where are you located"})
_SERVICES = frozenset({"services", "what services do you offer", "what services are available"})
_CONTACT = frozenset({"contact", "phone number", "what is your phone number", "how can i contact the business"})


def _clean(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().strip().rstrip("?.!").split())


def _label(value: str, limit: int) -> str | None:
    # A small structural check on separately reviewed facts, not a moderation filter.
    if not isinstance(value, str) or not (0 < len(value) <= limit) or value != value.strip():
        return None
    if not any(ch.isalnum() for ch in value):
        return None
    if not all(ch.isalnum() or unicodedata.category(ch).startswith("M") or ch in _MARKS for ch in value):
        return None
    return value


def _public_address(address: PublishedAddress | None) -> str | None:
    if not isinstance(address, PublishedAddress):
        return None
    number = _label(address.street_number, 10)
    street = _label(address.street, 60)
    locality = _label(address.locality, 50)
    postal = _label(address.postal_code, 12)
    if not (number and number[0].isascii() and number[0].isdigit() and street and locality and postal):
        return None
    return f"The published address is {number} {street}, {locality}, {postal}."


def _zone(value: str) -> ZoneInfo | None:
    if not isinstance(value, str) or not 0 < len(value) <= 64:
        return None
    try:
        return ZoneInfo(value)
    except (ValueError, ZoneInfoNotFoundError):
        return None


def _day(match: str, now: datetime | None, zone: ZoneInfo) -> int | None:
    if match not in ("today", "tomorrow"):
        return next((day for day, name in enumerate(DAYS) if name.casefold() == match), None)
    if not isinstance(now, datetime) or now.tzinfo is None:
        return None
    try:
        if now.utcoffset() is None:
            return None
        local = now.astimezone(zone).date()
        return (local + timedelta(days=match == "tomorrow")).weekday()
    except (OverflowError, TypeError, ValueError):
        return None


def _clock(t: time) -> str:
    minutes = f":{t.minute:02d}" if t.minute else ""
    return f"{t.hour % 12 or 12}{minutes} {'am' if t.hour < 12 else 'pm'}"


def _valid_intervals(intervals: tuple[tuple[time, time], ...]) -> bool:
    if not isinstance(intervals, tuple) or len(intervals) > 3:
        return False
    previous_end = None
    for interval in intervals:
        if not isinstance(interval, tuple) or len(interval) != 2:
            return False
        start, end = interval
        if not all(isinstance(t, time) and t.tzinfo is None and t.second == t.microsecond == 0 for t in (start, end)):
            return False
        if start >= end or (previous_end is not None and start < previous_end):
            return False
        previous_end = end
    return True


def _hours(facts: PublishedFacts, weekday: int) -> str | None:
    if not isinstance(facts.regular_hours, tuple) or len(facts.regular_hours) > len(DAYS):
        return None
    by_day: dict[int, tuple[tuple[time, time], ...]] = {}
    for schedule in facts.regular_hours:
        if (
            not isinstance(schedule, Hours)
            or type(schedule.weekday) is not int
            or not 0 <= schedule.weekday < len(DAYS)
            or schedule.weekday in by_day
            or not _valid_intervals(schedule.intervals)
        ):
            return None
        by_day[schedule.weekday] = schedule.intervals
    intervals = by_day.get(weekday)
    if intervals is None:
        return None
    if not intervals:
        return f"The business's regular schedule lists {DAYS[weekday]} as closed."
    blocks = " and ".join(f"{_clock(start)} to {_clock(end)}" for start, end in intervals)
    return f"The regular {DAYS[weekday]} hours are {blocks}, local time."


def _services(facts: PublishedFacts) -> list[tuple[str, PublishedPrice | None]]:
    if not isinstance(facts.services, tuple) or len(facts.services) > MAX_SERVICES:
        return []
    rows = []
    for item in facts.services:
        if not isinstance(item, PublishedService) or not (label := _label(item.label, 40)):
            return []
        if item.price is not None and not _valid_price(item.price):
            return []
        rows.append((label, item.price))
    return rows


def _valid_price(price: PublishedPrice) -> bool:
    return (
        isinstance(price, PublishedPrice)
        and type(price.from_minor_units) is int
        and 0 <= price.from_minor_units <= 99_999_999
        and isinstance(price.currency, Currency)
    )


def _price(service: str, facts: PublishedFacts) -> str | None:
    matches = [(label, price) for label, price in _services(facts) if _clean(label) == service]
    if len(matches) != 1:
        return None
    label, price = matches[0]
    if price is None:
        return None
    major, minor = divmod(price.from_minor_units, 100)
    unit, fraction = ("pound", "pence") if price.currency is Currency.GBP else ("rupee", "paise")
    whole = f"{major:,} {unit}{'' if major == 1 else 's'}"
    minor_name = "penny" if minor == 1 and price.currency is Currency.GBP else fraction
    amount = f"{whole} and {minor} {minor_name}" if minor else whole
    return f"The published starting price for {label} is {amount}."


def answer_faq(utterance: str, facts: PublishedFacts, *, now: datetime | None = None) -> str:
    """Return a fixed-template response; unmatched or unverified data stay unknown."""
    if not isinstance(utterance, str) or len(utterance) > MAX_INPUT or not isinstance(facts, PublishedFacts):
        return UNKNOWN
    intent = _clean(utterance)
    if _ACTION.fullmatch(intent):
        return UNSUPPORTED
    if intent in _CONTACT:
        if not isinstance(facts.phone, str) or not CONTACT_PATTERN.fullmatch(facts.phone):
            return UNKNOWN
        return f"The published business phone number is {facts.phone}."
    if intent in _ADDRESS:
        return _public_address(facts.address) or UNKNOWN
    if intent in _SERVICES:
        labels = [label for label, _ in _services(facts)]
        if not labels or len({_clean(label) for label in labels}) != len(labels):
            return UNKNOWN
        reply = f"The published services include {', '.join(labels)}."
        return reply if len(reply) <= MAX_REPLY else UNKNOWN
    if m := _HOURS.fullmatch(intent):
        zone = _zone(facts.timezone)
        if zone is None:
            return UNKNOWN
        requested = m["day"]
        if not requested:
            return ASK_HOURS
        weekday = _day(requested, now, zone)
        return (_hours(facts, weekday) if weekday is not None else None) or UNKNOWN
    if m := _PRICE.fullmatch(intent):
        return _price(m["label"], facts) or UNKNOWN
    return UNKNOWN

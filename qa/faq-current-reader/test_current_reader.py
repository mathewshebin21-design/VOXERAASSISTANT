from datetime import UTC, datetime, time, timedelta
from uuid import UUID

import pytest
from app.voice import phone_faq as faq
from app.voice import phone_faq_publication as pub
from current_reader import SELECT_CURRENT, read_fixture_turn, render_row

ORG = UUID(int=7101)
OTHER = UUID(int=7102)
NOW = datetime(2026, 12, 4, 12, tzinfo=UTC)
APPROVED_FACTS = faq.PublishedFacts(
    "Europe/London",
    (faq.Hours(0, ((time(9), time(17)),)),),
    services=(faq.PublishedService("Clinic visit", faq.PublishedPrice(2500, faq.Currency.GBP)),),
)
DIGEST = bytes.fromhex(pub.reviewed_content_digest(APPROVED_FACTS))
SOURCE = bytes.fromhex("a9" * 32)
PAYLOAD = {
    "kind": "voxera.phone-faq.reviewed-content",
    "schema_version": 1,
    "timezone": "Europe/London",
    "address": None,
    "phone": None,
    "regular_hours": [{"weekday": 0, "intervals": [["09:00", "17:00"]]}],
    "services": [{"label": "Clinic visit", "price": {"from_minor_units": 2500, "currency": "GBP"}}],
}


def matching():
    return (
        ORG,
        4,
        12,
        SOURCE,
        DIGEST,
        ORG,
        4,
        "published",
        12,
        SOURCE,
        UUID(int=6),
        NOW - timedelta(minutes=5),
        NOW + timedelta(minutes=5),
        DIGEST,
        PAYLOAD,
        NOW,
    )


def test_routes_only_reviewed_payload_to_actual_renderer():
    def answer(question):
        return render_row(matching(), trusted_tenant=ORG, utterance=question)

    assert answer("How much is a clinic visit?") == "The published starting price for Clinic visit is 25 pounds."
    assert answer("book me in") == faq.UNSUPPORTED
    assert answer("Who works in the clinic?") == faq.UNKNOWN


@pytest.mark.parametrize(
    "position,value",
    [
        (0, OTHER),
        (5, OTHER),
        (1, 5),
        (2, 13),
        (3, b"x" * 32),
        (4, b"x" * 32),
        (6, None),
        (7, "revoked"),
        (8, 13),
        (9, b"x" * 32),
        (10, UUID(int=0)),
        (11, NOW + timedelta(seconds=1)),
        (12, NOW),
        (13, b"x" * 32),
        (14, {**PAYLOAD, "phone": "+440000000012"}),
        (14, {**PAYLOAD, "raw_private": "do not disclose"}),
        (14, {**PAYLOAD, "schema_version": True}),
        (14, {**PAYLOAD, "schema_version": 2}),
        (14, {**PAYLOAD, "regular_hours": [{"weekday": 0, "intervals": [["09:00:59", "17:00"]]}]}),
        (15, NOW.replace(tzinfo=None)),
    ],
)
def test_uncertain_or_modified_current_row_is_unavailable(position, value):
    row = list(matching())
    row[position] = value
    assert render_row(tuple(row), trusted_tenant=ORG, utterance="services") == faq.UNKNOWN


def test_storage_adapter_queries_only_one_current_snapshot():
    class Fixture:
        calls = []

        def execute(self, query, args):
            self.calls.append((query, args))
            return self

        def fetchone(self):
            return None

    fixture = Fixture()
    assert read_fixture_turn(fixture, trusted_tenant=ORG, utterance="services") == faq.UNKNOWN
    assert fixture.calls == [(SELECT_CURRENT, (ORG,))]
    assert read_fixture_turn(fixture, trusted_tenant=None, utterance="services") == faq.UNKNOWN
    assert len(fixture.calls) == 1

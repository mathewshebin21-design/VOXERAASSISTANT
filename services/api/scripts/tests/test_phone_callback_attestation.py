"""Pure fictional adapter evidence. No database, provider, or keys on disk."""

import hmac
import uuid
from dataclasses import replace

import pytest

from app.voice import phone_callback_attestation as callback

AUTH = b"a" * 32
RECEIPT = callback.ReceiptKey(5, b"b" * 32)
NOW = 1_800_000_000_000


@pytest.fixture
def sample():
    binding = callback.CallbackBinding(
        organization_id=uuid.UUID(int=1),
        call_id=uuid.UUID(int=2),
        call_ref="room-fictional",
        adapter_id="fictional-adapter",
        challenge_id="challenge-123",
        challenge_generation=1,
        prompt_attempt_id="prompt-123",
        prompt_version=7,
        media_session_id="media-123",
        media_clock_id="monotonic-123",
        participant_id="participant-123",
        draft_id="draft-123",
        draft_version=2,
    )
    payload = callback.CallbackPayload("Fictional Éva", "+447700900123", "Fictional enquiry")
    expected = callback.ExpectedCallback(
        binding=binding,
        payload=payload,
        auth_key_version=9,
        challenge_issued_at_ms=NOW - 5_000,
        challenge_expires_at_ms=NOW + 20_000,
        armed_media_sequence=8,
        armed_media_at_ms=100,
        media_expires_at_ms=1_000,
        enabled=True,
    )
    envelope = callback.CallbackEnvelope(
        version=1,
        method="post_playout_dtmf_v1",
        binding=binding,
        payload=payload,
        auth_key_version=9,
        issued_at_ms=NOW - 1_000,
        expires_at_ms=NOW + 10_000,
        playout_event_id="playout-123",
        playout_sequence=10,
        playout_at_ms=120,
        playout_completed=True,
        playout_interrupted=False,
        digit_event_id="digit-123",
        digit_sequence=11,
        digit_at_ms=220,
        digit="1",
        participant_connected=True,
        signature=b"",
    )
    return expected, envelope


def _sign(envelope, key=AUTH):
    return replace(envelope, signature=hmac.digest(key, callback._attestation_bytes(envelope), "sha256"))


def _verify(expected, envelope, *, adapter_key=AUTH, receipt_key=RECEIPT, now_ms=NOW):
    return callback.verify_callback_attestation(
        expected, envelope, adapter_key=adapter_key, receipt_key=receipt_key, now_ms=now_ms
    )


def test_verifies_fictional_evidence_without_returning_payload_and_uses_separate_keys(sample):
    expected, original = sample
    first = _sign(original)
    proof = _verify(expected, first)
    assert proof.organization_id == expected.binding.organization_id
    assert proof.call_id == expected.binding.call_id
    assert proof.challenge_id == expected.binding.challenge_id
    assert proof.challenge_generation == 1
    assert proof.digest_key_version == RECEIPT.version
    assert len(proof.proof_hmac) == 32 and proof.proof_hmac != first.signature
    assert "Fictional" not in repr(expected)
    assert "447700900123" not in repr(first)
    assert repr(proof.proof_hmac) not in repr(proof)
    with pytest.raises(callback.AttestationRejected):
        _verify(expected, first, receipt_key=callback.ReceiptKey(6, AUTH))
    assert _verify(expected, first, receipt_key=callback.ReceiptKey(6, b"c" * 32)).proof_hmac != proof.proof_hmac


def test_legitimate_resigning_preserves_receipt_identity_but_not_signature(sample):
    expected, original = sample
    first = _sign(original)
    new_key = b"c" * 32
    renewed = _sign(replace(original, auth_key_version=10, issued_at_ms=NOW, expires_at_ms=NOW + 12_000), new_key)
    renewed_expected = replace(expected, auth_key_version=10)
    assert first.signature != renewed.signature
    assert _verify(expected, first).proof_hmac == _verify(renewed_expected, renewed, adapter_key=new_key).proof_hmac
    with pytest.raises(callback.AttestationRejected):
        _verify(expected, renewed, adapter_key=new_key)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("organization_id", uuid.UUID(int=3)),
        ("call_id", uuid.UUID(int=4)),
        ("call_ref", "room-elsewhere"),
        ("adapter_id", "adapter-elsewhere"),
        ("challenge_id", "challenge-replaced"),
        ("challenge_generation", 2),
        ("prompt_attempt_id", "different-prompt"),
        ("prompt_version", 6),
        ("media_session_id", "changed-session"),
        ("media_clock_id", "other-clock"),
        ("participant_id", "other-participant"),
        ("draft_id", "other-draft"),
        ("draft_version", 3),
    ],
)
def test_even_valid_mac_cannot_replace_expected_binding(sample, field, value):
    expected, original = sample
    foreign = _sign(replace(original, binding=replace(original.binding, **{field: value})))
    with pytest.raises(callback.AttestationRejected, match="^Callback attestation rejected$"):
        _verify(expected, foreign)


@pytest.mark.parametrize(
    "change",
    [
        {"version": 2},
        {"method": "other_method"},
        {"auth_key_version": 10},
        {"playout_completed": False},
        {"playout_interrupted": True},
        {"participant_connected": False},
        {"digit": "2"},
        {"digit": "１"},
        {"digit_event_id": "playout-123"},
        {"digit_sequence": 10},
        {"digit_at_ms": 120},
        {"digit_at_ms": 31_000},
        {"issued_at_ms": NOW + 1},
        {"expires_at_ms": NOW},
        {"expires_at_ms": NOW + 100_000},
    ],
)
def test_valid_mac_does_not_override_method_media_or_expiry_gates(sample, change):
    expected, original = sample
    with pytest.raises(callback.AttestationRejected):
        _verify(expected, _sign(replace(original, **change)))


@pytest.mark.parametrize(
    "observation",
    [
        {"playout_sequence": 7},  # correct wall/media time but pre-challenge sequence
        {"playout_sequence": 8},  # cannot reuse the arming observation
        {"playout_at_ms": 99},  # correct sequence but pre-challenge media time
        {"playout_at_ms": 100},  # equal to arming time is not later
        {"digit_at_ms": 1_000},  # expiry is exclusive in the media clock too
    ],
)
def test_fresh_wall_signature_does_not_make_stale_challenge_media_fresh(sample, observation):
    expected, original = sample
    refreshed = replace(original, issued_at_ms=NOW, expires_at_ms=NOW + 15_000)
    assert _verify(expected, _sign(refreshed)).proof_hmac
    stale_media = _sign(replace(refreshed, **observation))
    with pytest.raises(callback.AttestationRejected):
        _verify(expected, stale_media)


def test_returning_to_an_old_challenge_identity_never_replays_old_generation(sample):
    expected, original = sample
    old_a = _sign(original)
    old_digest = _verify(expected, old_a).proof_hmac
    mid_binding = replace(expected.binding, challenge_id="middle-b", challenge_generation=2)
    assert _verify(replace(expected, binding=mid_binding), _sign(replace(original, binding=mid_binding))).proof_hmac
    next_a_binding = replace(expected.binding, challenge_generation=3)
    current = replace(expected, binding=next_a_binding)
    with pytest.raises(callback.AttestationRejected):
        _verify(current, old_a)
    # A fresh wall signature cannot save evidence from the old generation.
    with pytest.raises(callback.AttestationRejected):
        _verify(current, _sign(replace(original, issued_at_ms=NOW, expires_at_ms=NOW + 12_000)))
    new_result = _verify(current, _sign(replace(original, binding=next_a_binding)))
    assert new_result.challenge_generation == 3 and new_result.proof_hmac != old_digest


@pytest.mark.parametrize(
    "change",
    [
        {"armed_media_sequence": True},
        {"armed_media_at_ms": -1},
        {"media_expires_at_ms": 30_101},
    ],
)
def test_malformed_or_unbounded_expected_media_window_fails_closed(sample, change):
    expected, original = sample
    with pytest.raises(callback.AttestationRejected):
        _verify(replace(expected, **change), _sign(original))


@pytest.mark.parametrize(
    "change",
    [
        {"version": True},
        {"auth_key_version": True},
        {"issued_at_ms": float(NOW)},
        {"expires_at_ms": 2**90},
        {"playout_completed": 1},
        {"digit_sequence": True},
        {"digit_at_ms": -1},
        {"participant_connected": 1},
        {"signature": "a" * 32},
    ],
)
def test_shape_rejects_bad_types_without_encoding_or_leak(sample, change):
    expected, original = sample
    with pytest.raises(callback.AttestationRejected):
        _verify(expected, replace(_sign(original), **change))


def test_draft_content_must_be_authoritative_bounded_and_canonical(sample):
    expected, original = sample
    wrong_payload = replace(original.payload, summary="Other fictional enquiry")
    with pytest.raises(callback.AttestationRejected):
        _verify(expected, _sign(replace(original, payload=wrong_payload)))
    for malformed in (
        replace(original.payload, caller_name="Fictional E\u0301va"),
        replace(original.payload, caller_phone="+４４7700900123"),
        replace(original.payload, summary="x" * 1001),
        replace(original.payload, summary="line\nbreak"),
    ):
        with pytest.raises(callback.AttestationRejected):
            _verify(replace(expected, payload=malformed), _sign(replace(original, payload=malformed)))


def test_disabled_bad_signature_stale_challenge_and_unknown_keys_fail_closed(sample):
    expected, original = sample
    signed = _sign(original)
    with pytest.raises(callback.AttestationRejected):
        _verify(replace(expected, enabled=False), signed)
    with pytest.raises(callback.AttestationRejected):
        _verify(replace(expected, enabled=1), signed)
    with pytest.raises(callback.AttestationRejected):
        _verify(expected, replace(signed, signature=b"z" * 32))
    with pytest.raises(callback.AttestationRejected):
        _verify(expected, signed, adapter_key=b"z" * 32)
    with pytest.raises(callback.AttestationRejected):
        _verify(expected, signed, now_ms=signed.expires_at_ms)
    with pytest.raises(callback.AttestationRejected):
        _verify(replace(expected, challenge_expires_at_ms=NOW + 130_000), signed)
    with pytest.raises(callback.AttestationRejected):
        _verify(expected, signed, receipt_key=callback.ReceiptKey(True, b"b" * 32))


def test_framing_separates_fields_and_domains():
    frame = callback._frame
    assert frame(b"test", ("ab", "c")) != frame(b"test", ("a", "bc"))
    assert frame(b"one", ("ab", "c")) != frame(b"two", ("ab", "c"))
    assert frame(b"v1\0", (b"ab", 1, True)).hex() == "7631000000000261620000000800000000000000010000000101"

"""Pure, unwired adapter attestation prototype; no physical-media verifier.

Authentication of an adapter assertion is not proof of carrier origin, remote
audibility, participant control, or legal consent. Durable challenges, current
carrier/participant authority, key custody and transaction-level consumption
must be reviewed separately. Never construct the expected context from a request.
"""

import hashlib
import hmac
import re
import unicodedata
import uuid
from dataclasses import dataclass, field

_AUTH_DOMAIN = b"voxera.phone.callback.attestation.v1\0"
_RECEIPT_DOMAIN = b"voxera.phone.callback.receipt.v1\0"
_METHOD = "post_playout_dtmf_v1"
_MAX_WALL_MS = 120_000
_MAX_MEDIA_WINDOW_MS = 30_000
_MAX_INT = 2**63 - 1
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_REF = re.compile(r"[A-Za-z0-9_-]{8,64}\Z")
_PHONE = re.compile(r"\+[1-9][0-9]{7,14}\Z")


class AttestationRejected(ValueError):
    """Safe failure with no evidence, secret, or payload in the message."""


@dataclass(frozen=True, slots=True)
class CallbackBinding:
    organization_id: uuid.UUID
    call_id: uuid.UUID
    call_ref: str = field(repr=False)
    adapter_id: str = field(repr=False)
    challenge_id: str = field(repr=False)
    challenge_generation: int
    prompt_attempt_id: str = field(repr=False)
    prompt_version: int
    media_session_id: str = field(repr=False)
    media_clock_id: str = field(repr=False)
    participant_id: str = field(repr=False)
    draft_id: str = field(repr=False)
    draft_version: int


@dataclass(frozen=True, slots=True)
class CallbackPayload:
    caller_name: str = field(repr=False)
    caller_phone: str = field(repr=False)
    summary: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class ExpectedCallback:
    """Server-owned authoritative snapshot, not evidence of live media.

    Challenge arming captures both media floors and its expiry in the bound
    monotonic clock domain. Signing or renewing the wall-clock envelope never
    moves these floors.
    """

    binding: CallbackBinding = field(repr=False)
    payload: CallbackPayload = field(repr=False)
    auth_key_version: int
    challenge_issued_at_ms: int
    challenge_expires_at_ms: int
    armed_media_sequence: int
    armed_media_at_ms: int
    media_expires_at_ms: int
    enabled: bool = False


@dataclass(frozen=True, slots=True)
class CallbackEnvelope:
    version: int
    method: str
    binding: CallbackBinding = field(repr=False)
    payload: CallbackPayload = field(repr=False)
    auth_key_version: int
    issued_at_ms: int
    expires_at_ms: int
    playout_event_id: str = field(repr=False)
    playout_sequence: int
    playout_at_ms: int
    playout_completed: bool
    playout_interrupted: bool
    digit_event_id: str = field(repr=False)
    digit_sequence: int
    digit_at_ms: int
    digit: str = field(repr=False)
    participant_connected: bool
    signature: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class ReceiptKey:
    version: int
    secret: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class ValidatedCallbackEvidence:
    """Opaque storage inputs, not an admission, consent, or consumption receipt."""

    organization_id: uuid.UUID
    call_id: uuid.UUID
    call_ref: str = field(repr=False)
    challenge_id: str = field(repr=False)
    challenge_generation: int
    expires_at_ms: int
    digest_key_version: int
    proof_hmac: bytes = field(repr=False)


def _reject() -> None:
    raise AttestationRejected("Callback attestation rejected")


def _integer(value: int, *, low: int = 0, high: int = _MAX_INT) -> bool:
    return type(value) is int and low <= value <= high


def _opaque(value: str, *, pattern: re.Pattern[str] = _ID) -> bool:
    return type(value) is str and bool(pattern.fullmatch(value))


def _canonical(value: str, limit: int) -> bool:
    return (
        type(value) is str
        and 0 < len(value) <= limit
        and value == value.strip()
        and value.isprintable()
        and value == unicodedata.normalize("NFC", value)
    )


def _binding_ok(binding: CallbackBinding) -> bool:
    return (
        type(binding) is CallbackBinding
        and type(binding.organization_id) is uuid.UUID
        and type(binding.call_id) is uuid.UUID
        and binding.organization_id.int != 0
        and binding.call_id.int != 0
        and _opaque(binding.call_ref, pattern=_REF)
        and _integer(binding.prompt_version, low=1)
        and _integer(binding.draft_version, low=1)
        and _integer(binding.challenge_generation, low=1, high=2**31 - 1)
        and all(
            _opaque(value)
            for value in (
                binding.adapter_id,
                binding.challenge_id,
                binding.prompt_attempt_id,
                binding.media_session_id,
                binding.media_clock_id,
                binding.participant_id,
                binding.draft_id,
            )
        )
    )


def _payload_ok(payload: CallbackPayload) -> bool:
    return (
        type(payload) is CallbackPayload
        and _canonical(payload.caller_name, 120)
        and _opaque(payload.caller_phone, pattern=_PHONE)
        and _canonical(payload.summary, 1000)
    )


def _frame(domain: bytes, values: tuple[bytes | str | int | bool, ...]) -> bytes:
    fields = []
    for value in values:
        if type(value) is bool:
            raw = b"\1" if value else b"\0"
        elif type(value) is int:
            raw = value.to_bytes(8, "big")
        elif type(value) is str:
            raw = value.encode("utf-8")
        else:
            raw = value
        fields.extend((len(raw).to_bytes(4, "big"), raw))
    return domain + b"".join(fields)


def _stable_fields(envelope: CallbackEnvelope) -> tuple[bytes | str | int | bool, ...]:
    b, p = envelope.binding, envelope.payload
    return (
        envelope.version,
        envelope.method,
        b.adapter_id,
        b.organization_id.bytes,
        b.call_id.bytes,
        b.call_ref,
        b.challenge_id,
        b.challenge_generation,
        b.prompt_attempt_id,
        b.prompt_version,
        b.media_session_id,
        b.media_clock_id,
        b.participant_id,
        b.draft_id,
        b.draft_version,
        envelope.playout_event_id,
        envelope.playout_sequence,
        envelope.playout_at_ms,
        envelope.playout_completed,
        envelope.playout_interrupted,
        envelope.digit_event_id,
        envelope.digit_sequence,
        envelope.digit_at_ms,
        envelope.digit,
        envelope.participant_connected,
        p.caller_name,
        p.caller_phone,
        p.summary,
    )


def _attestation_bytes(envelope: CallbackEnvelope) -> bytes:
    """Canonical signing bytes after shape checks. The signature is not framed."""
    return _frame(
        _AUTH_DOMAIN,
        _stable_fields(envelope) + (envelope.auth_key_version, envelope.issued_at_ms, envelope.expires_at_ms),
    )


def _valid_windows(expected: ExpectedCallback, envelope: CallbackEnvelope, now_ms: int) -> bool:
    return all(
        _integer(value)
        for value in (
            expected.challenge_issued_at_ms,
            expected.challenge_expires_at_ms,
            envelope.issued_at_ms,
            envelope.expires_at_ms,
            now_ms,
        )
    ) and (
        expected.challenge_issued_at_ms
        <= envelope.issued_at_ms
        <= now_ms
        < envelope.expires_at_ms
        <= expected.challenge_expires_at_ms
        <= expected.challenge_issued_at_ms + _MAX_WALL_MS
    )


def _valid_media(expected: ExpectedCallback, envelope: CallbackEnvelope) -> bool:
    return (
        envelope.playout_completed is True
        and envelope.playout_interrupted is False
        and envelope.participant_connected is True
        and type(envelope.digit) is str
        and envelope.digit == "1"
        and _opaque(envelope.playout_event_id)
        and _opaque(envelope.digit_event_id)
        and envelope.playout_event_id != envelope.digit_event_id
        and all(
            _integer(value)
            for value in (
                expected.armed_media_sequence,
                expected.armed_media_at_ms,
                expected.media_expires_at_ms,
                envelope.playout_sequence,
                envelope.digit_sequence,
                envelope.playout_at_ms,
                envelope.digit_at_ms,
            )
        )
        and expected.armed_media_sequence < envelope.playout_sequence < envelope.digit_sequence
        and expected.armed_media_at_ms < envelope.playout_at_ms < envelope.digit_at_ms < expected.media_expires_at_ms
        and expected.media_expires_at_ms - expected.armed_media_at_ms <= _MAX_MEDIA_WINDOW_MS
    )


def verify_callback_attestation(
    expected: ExpectedCallback,
    envelope: CallbackEnvelope,
    *,
    adapter_key: bytes,
    receipt_key: ReceiptKey,
    now_ms: int,
) -> ValidatedCallbackEvidence:
    """Authenticate a bounded adapter assertion and derive a separate receipt digest.

    The caller must select both keys from independently trusted context. For a
    replay, it supplies the already recorded receipt key version. This pure
    routine cannot enforce key lifecycle, cross-restart consumption, or
    current-connection state. Check authoritative state and expiry again inside
    the future callback transaction before allowing a new save. Match the
    exact challenge ID and generation locked within that transaction to the
    validated evidence and its receipt. Construct that
    writer DTO from the same immutable expected payload and transactionally
    authoritative scope used here, never from a fresh caller-built payload.
    """
    if (
        type(expected) is not ExpectedCallback
        or expected.enabled is not True
        or type(envelope) is not CallbackEnvelope
        or type(envelope.version) is not int
        or envelope.version != 1
        or type(envelope.method) is not str
        or envelope.method != _METHOD
        or not _binding_ok(expected.binding)
        or not _binding_ok(envelope.binding)
        or not _payload_ok(expected.payload)
        or not _payload_ok(envelope.payload)
        or expected.binding != envelope.binding
        or expected.payload != envelope.payload
        or not _integer(expected.auth_key_version, low=1, high=32767)
        or not _integer(envelope.auth_key_version, low=1, high=32767)
        or expected.auth_key_version != envelope.auth_key_version
        or type(adapter_key) is not bytes
        or len(adapter_key) != 32
        or type(receipt_key) is not ReceiptKey
        or not _integer(receipt_key.version, low=1, high=32767)
        or type(receipt_key.secret) is not bytes
        or len(receipt_key.secret) != 32
        or hmac.compare_digest(adapter_key, receipt_key.secret)
        or type(envelope.signature) is not bytes
        or len(envelope.signature) != 32
        or not _valid_windows(expected, envelope, now_ms)
        or not _valid_media(expected, envelope)
    ):
        _reject()
    authentic = hmac.digest(adapter_key, _attestation_bytes(envelope), hashlib.sha256)
    if not hmac.compare_digest(authentic, envelope.signature):
        _reject()
    proof_hmac = hmac.digest(
        receipt_key.secret,
        _frame(_RECEIPT_DOMAIN, _stable_fields(envelope) + (receipt_key.version,)),
        hashlib.sha256,
    )
    return ValidatedCallbackEvidence(
        organization_id=expected.binding.organization_id,
        call_id=expected.binding.call_id,
        call_ref=expected.binding.call_ref,
        challenge_id=expected.binding.challenge_id,
        challenge_generation=expected.binding.challenge_generation,
        expires_at_ms=envelope.expires_at_ms,
        digest_key_version=receipt_key.version,
        proof_hmac=proof_hmac,
    )

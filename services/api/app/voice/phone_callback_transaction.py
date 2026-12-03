"""Unwired callback transaction prototype; never import it into a live route.

The frozen expected context and three key roles belong to a future reviewed
authority, not request JSON. This module establishes no physical media or legal
consent. It creates no API, provider, outbox, or notification. Use an explicit
restricted READ COMMITTED transaction with parameter-redacted SQL and safe
database logging. A provisional case must not be acknowledged before commit.
"""

import hmac
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from ..platform import APP_ROLE
from .phone_callback_attestation import (
    AttestationRejected,
    CallbackEnvelope,
    ExpectedCallback,
    ReceiptKey,
    ValidatedCallbackEvidence,
    _binding_ok,
    _frame,
    _payload_ok,
    verify_callback_attestation,
)
from .phone_callback_storage import StoredCallback, VerifiedPhoneCallback, store_phone_callback

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class CallbackTransactionRejected(ValueError):
    """Safe rejection: no raw DB details, proof, or caller data."""


@dataclass(frozen=True, slots=True)
class ChallengeKey:
    version: int
    secret: bytes = field(repr=False)


def _reject() -> None:
    raise CallbackTransactionRejected("Callback transaction not eligible")


def _challenge_commitments(expected: ExpectedCallback, key: ChallengeKey) -> tuple[bytes, bytes]:
    """Domain-separated commitments which can be computed before arming.

    PostgreSQL generates armed_at during insert. It is verified separately
    from the locked row, not included in either pre-insert commitment.
    """
    b, p = expected.binding, expected.payload
    bound = (
        b.organization_id.bytes,
        b.call_id.bytes,
        b.call_ref,
        b.challenge_id,
        b.challenge_generation,
        b.prompt_attempt_id,
        b.prompt_version,
        b.draft_id,
        b.draft_version,
        expected.challenge_expires_at_ms,
        expected.armed_media_sequence,
        expected.armed_media_at_ms,
        expected.media_expires_at_ms,
        key.version,
    )
    draft = bound + (p.caller_name, p.caller_phone, p.summary)
    media = bound + (b.adapter_id, b.media_session_id, b.media_clock_id, b.participant_id, expected.auth_key_version)
    return (
        hmac.digest(key.secret, _frame(b"voxera.phone.callback.challenge-draft.v1\0", draft), "sha256"),
        hmac.digest(key.secret, _frame(b"voxera.phone.callback.challenge-media.v1\0", media), "sha256"),
    )


def _micros(value: datetime) -> int:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        _reject()
    age = value - _EPOCH
    return (age.days * 86_400 + age.seconds) * 1_000_000 + age.microseconds


def _keys_ok(challenge: ChallengeKey, adapter: bytes, receipt: ReceiptKey) -> bool:
    return (
        type(challenge) is ChallengeKey
        and type(challenge.version) is int
        and 0 < challenge.version <= 32767
        and type(challenge.secret) is bytes
        and len(challenge.secret) == 32
        and type(adapter) is bytes
        and len(adapter) == 32
        and type(receipt) is ReceiptKey
        and type(receipt.secret) is bytes
        and len(receipt.secret) == 32
        and not hmac.compare_digest(challenge.secret, adapter)
        and not hmac.compare_digest(challenge.secret, receipt.secret)
    )


def _restricted_role(conn: Connection) -> bool:
    """Check the actual database identity, not only the configured URL."""
    return (
        conn.execute(
            text(
                """
            SELECT current_user = :role AND session_user = :role
                    AND NOT r.rolsuper AND NOT r.rolbypassrls
                    AND current_setting('row_security') = 'on'
                    AND NOT pg_has_role(r.oid, d.datdba, 'MEMBER')
                    AND NOT EXISTS (
                        SELECT 1 FROM pg_catalog.pg_roles elevated
                        WHERE (elevated.rolsuper OR elevated.rolbypassrls)
                          AND pg_has_role(r.oid, elevated.oid, 'MEMBER')
                    )
                    AND (
                        SELECT count(*) = 4 AND bool_and(c.relrowsecurity
                            AND NOT pg_has_role(r.oid, c.relowner, 'MEMBER'))
                        FROM pg_catalog.pg_class c
                        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public' AND c.relkind = 'r'
                          AND c.relname IN ('calls', 'caller_messages', 'phone_callback_receipts',
                                            'phone_callback_challenges')
                    )
            FROM pg_catalog.pg_roles r
            JOIN pg_catalog.pg_database d ON d.datname = current_database()
            WHERE r.rolname = current_user
            """
            ),
            {"role": APP_ROLE},
        ).scalar_one_or_none()
        is True
    )


def _consume(
    conn: Connection, challenge_id: uuid.UUID, evidence: ValidatedCallbackEvidence, case: StoredCallback
) -> None:
    proof_expires = _EPOCH + timedelta(milliseconds=evidence.expires_at_ms)
    updated = conn.execute(
        text(
            """
            UPDATE public.phone_callback_challenges c SET status = 'consumed'
            WHERE c.organization_id = :org AND c.call_id = :call AND c.challenge_id = :challenge
              AND c.generation = :generation AND c.status = 'armed'
              AND clock_timestamp() < least(c.expires_at, :proof_expires)
              AND EXISTS (
                  SELECT 1 FROM public.phone_callback_receipts r
                  WHERE r.organization_id = c.organization_id AND r.call_id = c.call_id
                    AND r.case_id = :case AND r.proof_hmac = :proof AND r.digest_key_version = :key_version
              )
            RETURNING c.challenge_id
            """
        ),
        {
            "org": evidence.organization_id,
            "call": evidence.call_id,
            "challenge": challenge_id,
            "generation": evidence.challenge_generation,
            "proof_expires": proof_expires,
            "case": case.case_id,
            "proof": evidence.proof_hmac,
            "key_version": evidence.digest_key_version,
        },
    ).scalar_one_or_none()
    if updated != challenge_id:
        _reject()


def persist_attested_callback(
    conn: Connection,
    expected: ExpectedCallback,
    envelope: CallbackEnvelope,
    *,
    challenge_key: ChallengeKey,
    adapter_key: bytes,
    receipt_key: ReceiptKey,
) -> StoredCallback:
    """Validate, save and consume in one savepoint under Call -> Challenge locks.

    No current proof authority or live activation is implied. This path refuses
    all previously consumed confirmations; later read-only recovery needs its
    own reviewed binding. The caller controls the outer commit/rollback.
    """
    if (
        type(expected) is not ExpectedCallback
        or expected.enabled is not True
        or not _binding_ok(expected.binding)
        or not _payload_ok(expected.payload)
        or not conn.in_transaction()
        or not conn.engine.hide_parameters
        or not _keys_ok(challenge_key, adapter_key, receipt_key)
    ):
        _reject()
    try:
        if conn.get_isolation_level() != "READ COMMITTED" or not _restricted_role(conn):
            _reject()
        with conn.begin_nested():
            return _persist(conn, expected, envelope, challenge_key, adapter_key, receipt_key)
    except (DBAPIError, AttestationRejected):
        raise CallbackTransactionRejected("Callback transaction not eligible") from None


def _persist(conn, expected, envelope, challenge_key, adapter_key, receipt_key):
    b = expected.binding
    if conn.execute(text("SELECT public.app_org()")).scalar_one() != b.organization_id:
        _reject()
    scope = {"org": b.organization_id, "call": b.call_id}
    call = conn.execute(
        text(
            "SELECT id FROM public.calls WHERE organization_id = :org AND id = :call AND external_ref = :ref "
            "AND channel = 'phone' AND created_by IS NULL AND status = 'in_progress' "
            "AND ai_disclosure_played AND recording_notice_played FOR UPDATE"
        ),
        {**scope, "ref": b.call_ref},
    ).scalar_one_or_none()
    if call is None:
        _reject()
    challenge = (
        conn.execute(
            text(
                "SELECT challenge_id, generation, status, prompt_attempt_id, draft_id, draft_version, media_clock_id,"
                " armed_at, expires_at, armed_media_sequence, armed_media_at_ms, media_expires_at_ms,"
                " draft_hmac, media_binding_hmac, digest_key_version FROM public.phone_callback_challenges "
                "WHERE organization_id = :org AND call_id = :call FOR UPDATE"
            ),
            scope,
        )
        .mappings()
        .one_or_none()
    )
    # PostgreSQL wall clock sampled after both possibly blocking locks; never
    # query clock_timestamp() in the SELECT that may have waited.
    now = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
    if (
        challenge is None
        or challenge["status"] != "armed"
        or not challenge["armed_at"] <= now < challenge["expires_at"]
        or (str(challenge["challenge_id"]), challenge["generation"]) != (b.challenge_id, b.challenge_generation)
        or str(challenge["prompt_attempt_id"]) != b.prompt_attempt_id
        or (str(challenge["draft_id"]), challenge["draft_version"]) != (b.draft_id, b.draft_version)
        or str(challenge["media_clock_id"]) != b.media_clock_id
        or challenge["digest_key_version"] != challenge_key.version
        # Conservative integer conversion: ceil arming, floor expiries.
        or (_micros(challenge["armed_at"]) + 999) // 1000 != expected.challenge_issued_at_ms
        or _micros(challenge["expires_at"]) // 1000 != expected.challenge_expires_at_ms
        or challenge["armed_media_sequence"] != expected.armed_media_sequence
        or challenge["armed_media_at_ms"] != expected.armed_media_at_ms
        or challenge["media_expires_at_ms"] != expected.media_expires_at_ms
    ):
        _reject()
    evidence = verify_callback_attestation(
        expected, envelope, adapter_key=adapter_key, receipt_key=receipt_key, now_ms=_micros(now) // 1000
    )
    draft_hmac, media_hmac = _challenge_commitments(expected, challenge_key)
    if (
        challenge["draft_hmac"] is None
        or challenge["media_binding_hmac"] is None
        or not hmac.compare_digest(bytes(challenge["draft_hmac"]), draft_hmac)
        or not hmac.compare_digest(bytes(challenge["media_binding_hmac"]), media_hmac)
    ):
        _reject()
    payload = expected.payload
    case = store_phone_callback(
        conn,
        VerifiedPhoneCallback(
            organization_id=evidence.organization_id,
            call_id=evidence.call_id,
            call_ref=evidence.call_ref,
            proof_hmac=evidence.proof_hmac,
            digest_key_version=evidence.digest_key_version,
            caller_name=payload.caller_name,
            caller_phone=payload.caller_phone,
            summary=payload.summary,
        ),
    )
    # Even a byte-identical standalone receipt is not proof that this bridge
    # created it and consumed this challenge in one transaction.
    if not case.created:
        _reject()
    _consume(conn, challenge["challenge_id"], evidence, case)
    return case

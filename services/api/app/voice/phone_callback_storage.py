"""Unwired phone callback persistence prototype.

The value object below is not authentication. A future reviewed boundary must
verify the signed live worker's scope and physical media evidence (including
prompt playout, correct participant/digit, expiry and ordering) before binding
the canonical case payload to an opaque versioned HMAC. No such verifier,
credentials, route, notification, or provider wiring exists here.
"""

import hmac
import re
import uuid
from dataclasses import dataclass, field

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

_CALL_REF = re.compile(r"[A-Za-z0-9_-]{8,64}\Z")
_PHONE = re.compile(r"\+[1-9][0-9]{7,14}\Z")
_SOURCE = "phone_callback"


class CallbackNotEligible(ValueError):
    """This transaction may not create or retrieve the requested phone case."""


class CallbackConflict(ValueError):
    """A previous confirmation prevents another case from being saved."""


class CallbackPersistenceError(RuntimeError):
    """Persistence failed; do not expose driver errors or bound parameters."""


@dataclass(frozen=True, slots=True)
class VerifiedPhoneCallback:
    """Internal nominal contract only; constructing this object proves nothing."""

    organization_id: uuid.UUID
    call_id: uuid.UUID
    call_ref: str = field(repr=False)
    proof_hmac: bytes = field(repr=False)
    digest_key_version: int
    caller_name: str = field(repr=False)
    caller_phone: str = field(repr=False)
    summary: str = field(repr=False)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.organization_id, uuid.UUID)
            or not isinstance(self.call_id, uuid.UUID)
            or not isinstance(self.call_ref, str)
            or not _CALL_REF.fullmatch(self.call_ref)
            or type(self.proof_hmac) is not bytes
            or len(self.proof_hmac) != 32
            or type(self.digest_key_version) is not int
            or not 0 < self.digest_key_version <= 32767
        ):
            raise CallbackNotEligible("Invalid callback proof shape")
        if (
            not isinstance(self.caller_phone, str)
            or not _PHONE.fullmatch(self.caller_phone)
            or not _canonical(self.caller_name, 120)
            or not _canonical(self.summary, 1000)
        ):
            raise CallbackNotEligible("Invalid canonical callback details")


def _canonical(value: str, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and value == value.strip() and value.isprintable()


@dataclass(frozen=True, slots=True)
class StoredCallback:
    """Provisional until outer commit; not a notification or callback receipt."""

    case_id: uuid.UUID
    created: bool


def _insert_receipt(conn: Connection, proof: VerifiedPhoneCallback, case_id: uuid.UUID) -> None:
    conn.execute(
        text(
            "INSERT INTO public.phone_callback_receipts "
            "(organization_id, call_id, case_id, proof_hmac, digest_key_version) "
            "VALUES (:org, :call, :case, :digest, :version)"
        ),
        {
            "org": proof.organization_id,
            "call": proof.call_id,
            "case": case_id,
            "digest": proof.proof_hmac,
            "version": proof.digest_key_version,
        },
    )


def store_phone_callback(conn: Connection, proof: VerifiedPhoneCallback) -> StoredCallback:
    """Save one plain staff inbox item, with no outbox, on an already scoped transaction.

    The caller must use the restricted runtime role, disable SQL parameter
    logging, and own the outer commit; do not acknowledge any save before it
    succeeds. A failed write rolls back its savepoint even if the caller catches
    the exception. No caller details or proof bytes are echoed as a result.
    """
    if not isinstance(proof, VerifiedPhoneCallback) or not conn.in_transaction():
        raise CallbackNotEligible("Callback requires an internal proof and scoped transaction")
    if not conn.engine.hide_parameters:
        raise CallbackNotEligible("Callback requires parameter-redacted database access")
    try:
        return _store(conn, proof)
    except DBAPIError:
        # SQLAlchemy/driver exceptions can contain bound caller data.
        raise CallbackPersistenceError("Callback persistence failed") from None


def _store(conn: Connection, proof: VerifiedPhoneCallback) -> StoredCallback:
    tenant = conn.execute(text("SELECT public.app_org()")).scalar_one()
    if tenant != proof.organization_id:
        raise CallbackNotEligible("Callback call not eligible")
    ids = {"org": proof.organization_id, "call": proof.call_id, "ref": proof.call_ref}
    # Same lock order as call termination/deletion. Read after locking, never
    # trust previously observed call state or follow a caller-supplied case ID.
    call = (
        conn.execute(
            text(
                "SELECT status, ai_disclosure_played, recording_notice_played FROM public.calls "
                "WHERE id = :call AND organization_id = :org AND external_ref = :ref "
                "AND channel = 'phone' AND created_by IS NULL FOR UPDATE"
            ),
            ids,
        )
        .mappings()
        .one_or_none()
    )
    if call is None or not call["ai_disclosure_played"] or not call["recording_notice_played"]:
        raise CallbackNotEligible("Callback call not eligible")

    prior = (
        conn.execute(
            text(
                "SELECT case_id, proof_hmac, digest_key_version FROM public.phone_callback_receipts "
                "WHERE organization_id = :org AND call_id = :call"
            ),
            {"org": proof.organization_id, "call": proof.call_id},
        )
        .mappings()
        .one_or_none()
    )
    if prior is not None:
        if (
            prior["case_id"] is None
            or prior["proof_hmac"] is None
            or prior["digest_key_version"] != proof.digest_key_version
            or not hmac.compare_digest(bytes(prior["proof_hmac"]), proof.proof_hmac)
        ):
            raise CallbackConflict("Previous callback confirmation cannot be replayed")
        # Serialize lookup of the existing case with its deletion. Do not lock
        # the receipt first: case erasure updates the receipt via an FK action.
        existing = conn.execute(
            text(
                "SELECT id FROM public.caller_messages WHERE id = :case AND organization_id = :org "
                "AND kind = 'callback' AND source = :source "
                "AND caller_name = :name AND caller_phone = :phone AND summary = :summary FOR SHARE"
            ),
            {
                "case": prior["case_id"],
                "org": proof.organization_id,
                "source": _SOURCE,
                "name": proof.caller_name,
                "phone": proof.caller_phone,
                "summary": proof.summary,
            },
        ).scalar_one_or_none()
        if existing is None:
            raise CallbackConflict("Previous callback case is unavailable")
        return StoredCallback(existing, created=False)

    if call["status"] != "in_progress":
        raise CallbackNotEligible("Callback call has ended")
    case_id = uuid.uuid4()
    with conn.begin_nested():
        # Do not use reception.leave_message(): it can enqueue notifications.
        conn.execute(
            text(
                "INSERT INTO public.caller_messages "
                "(id, organization_id, kind, summary, caller_name, caller_phone, urgent, status, source) "
                "VALUES (:id, :org, 'callback', :summary, :name, :phone, false, 'new', :source)"
            ),
            {
                "id": case_id,
                "org": proof.organization_id,
                "summary": proof.summary,
                "name": proof.caller_name,
                "phone": proof.caller_phone,
                "source": _SOURCE,
            },
        )
        _insert_receipt(conn, proof, case_id)
    return StoredCallback(case_id, created=True)

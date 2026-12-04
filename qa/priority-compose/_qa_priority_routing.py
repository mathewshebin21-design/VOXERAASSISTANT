"""Synthetic routing contract, not invoked by any VOXERA runtime."""

from dataclasses import dataclass
from enum import Enum, auto


class Reason(Enum):
    ROUTINE = auto()
    UNSUPPORTED = auto()
    HUMAN_REQUESTED = auto()
    URGENT_BUSINESS = auto()
    STAFF_DECISION = auto()
    EMERGENCY = auto()
    UNKNOWN = auto()


class Next(Enum):
    AI_HANDLE = auto()
    ASK_ONE_CLARIFYING_QUESTION = auto()
    OFFER_TRANSFER = auto()
    OFFER_CALLBACK = auto()
    USE_VERIFIED_PUBLIC_CONTACT = auto()
    SAY_HANDOFF_UNAVAILABLE = auto()
    SAFETY_SCRIPT_ONLY = auto()
    DO_NOT_OFFER_OR_RETRY = auto()


@dataclass(frozen=True, slots=True)
class Coverage:
    approved_live_transfer: bool = False
    scoped_staff_on_duty: bool = False
    verified_transfer_route: bool = False
    monitor_fresh: bool = False
    approved_callback_capture: bool = False
    accountable_queue_owner: bool = False
    queue_healthy_and_under_limit: bool = False
    within_monitored_collection_window: bool = False
    verified_public_contact: bool = False


def choose(
    reason: Reason, coverage: Coverage, *, reviewed_ai_action: bool = False,
    immediate_safety_signal: bool = False, already_clarified: bool = False,
) -> Next:
    """Routes or offers only. A valid offer never authorizes a call or a save."""
    if reason is Reason.EMERGENCY or immediate_safety_signal is True:
        return Next.SAFETY_SCRIPT_ONLY
    if reason is Reason.UNKNOWN or not isinstance(reason, Reason):
        return fallback(coverage) if already_clarified is True else Next.ASK_ONE_CLARIFYING_QUESTION
    if reason is Reason.ROUTINE and reviewed_ai_action is True:
        return Next.AI_HANDLE
    if reason in {Reason.HUMAN_REQUESTED, Reason.URGENT_BUSINESS, Reason.STAFF_DECISION} and all(
        value is True for value in (
            coverage.approved_live_transfer,
            coverage.scoped_staff_on_duty,
            coverage.verified_transfer_route,
            coverage.monitor_fresh,
        )
    ):
        return Next.OFFER_TRANSFER
    return fallback(coverage)


def fallback(coverage: Coverage) -> Next:
    """Consider callback admission against fresh operational coverage."""
    if all(value is True for value in (
        coverage.approved_callback_capture,
        coverage.accountable_queue_owner,
        coverage.queue_healthy_and_under_limit,
        coverage.within_monitored_collection_window,
        coverage.monitor_fresh,
    )):
        return Next.OFFER_CALLBACK
    if coverage.verified_public_contact is True:
        return Next.USE_VERIFIED_PUBLIC_CONTACT
    return Next.SAY_HANDOFF_UNAVAILABLE


def callback_status(*, durable_save_verified: bool) -> str:
    if durable_save_verified is True:
        return "I saved your request for staff review. I can’t confirm whether or when they’ll call back."
    return "I couldn’t confirm that your callback request was saved."


class TransferState(Enum):
    CONNECTED = auto()
    CONFIRMED_UNAVAILABLE = auto()
    UNCERTAIN = auto()


@dataclass(frozen=True, slots=True)
class TransferObservation:
    attempt_id: str
    tenant_id: str
    call_id: str
    recipient_id: str
    authenticated_and_current: bool
    recipient_accepted: bool
    bridge_confirmed: bool
    caller_connected: bool
    ended_without_bridge: bool


def decide_transfer_outcome(
    *, expected_identity: tuple[str, str, str, str], observed: TransferObservation | None
) -> TransferState:
    """Accept only an exact verified observation; a request or ring isn't a handoff."""
    if observed is None or not all(isinstance(v, str) and v for v in expected_identity):
        return TransferState.UNCERTAIN
    identity = (observed.attempt_id, observed.tenant_id, observed.call_id, observed.recipient_id)
    if identity != expected_identity or observed.authenticated_and_current is not True:
        return TransferState.UNCERTAIN
    if (
        observed.recipient_accepted is True
        and observed.bridge_confirmed is True
        and observed.caller_connected is True
        and observed.ended_without_bridge is False
    ):
        return TransferState.CONNECTED
    if (
        observed.ended_without_bridge is True
        and observed.bridge_confirmed is False
        and observed.recipient_accepted is False
    ):
        return TransferState.CONFIRMED_UNAVAILABLE
    return TransferState.UNCERTAIN


def after_transfer(
    result: TransferState, coverage: Coverage, *, caller_still_present: bool
) -> Next:
    """No retry or parallel callback while the bridge could already be connected."""
    if result is not TransferState.CONFIRMED_UNAVAILABLE or caller_still_present is not True:
        return Next.DO_NOT_OFFER_OR_RETRY
    return fallback(coverage)


def callback_can_attempt_save(
    coverage: Coverage, *, explicit_consent: bool, verified_readback: bool, caller_still_present: bool
) -> bool:
    """Recheck an authorized collection window after readback, before the dormant save seam."""
    return (
        explicit_consent is True and verified_readback is True and caller_still_present is True
        and fallback(coverage) is Next.OFFER_CALLBACK
    )

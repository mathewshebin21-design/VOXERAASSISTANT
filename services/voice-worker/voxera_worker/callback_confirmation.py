"""Offline pilot prototype. No provider SDK, persistence, or legal consent inference.

A future independently reviewed adapter must authenticate media events before
constructing these observations. The trust marker is not an authentication
mechanism. Both observations must share one adapter-owned monotonic time and
sequence domain, never request-body timestamps or model-generated events.
For digits, timestamp media-event occurrence, not callback reception. The
adapter must order and handle hangup or replacement before any side effect.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Decision(StrEnum):
    CONFIRM = "confirm_digit_observed"
    DECLINE = "decline_digit_observed"


@dataclass(frozen=True)
class Binding:
    draft_id: str
    call_id: str
    participant_id: str


@dataclass(frozen=True)
class Observation:
    binding: Binding
    sequence: int
    at_ms: int
    trusted: bool


@dataclass(frozen=True)
class PlayoutObservation(Observation):
    prompt_attempt_id: str
    completed: bool
    interrupted: bool


@dataclass(frozen=True)
class DigitObservation(Observation):
    digit: str


class CallbackConfirmation:
    """Single-use in-memory window, owned by one serialized call actor.

    The adapter must allocate a unique prompt attempt ID for these exact
    confirmation instructions. No cross-process exactly-once guarantee;
    discard the window on hangup or draft replacement and use durable replay
    protection separately before saving anything.
    """

    def __init__(self, binding: Binding, *, prompt_attempt_id: str, created_at_ms: int, expires_at_ms: int) -> None:
        if not all(
            isinstance(value, str) and value.strip()
            for value in (binding.draft_id, binding.call_id, binding.participant_id, prompt_attempt_id)
        ):
            raise ValueError("callback confirmation requires bound identifiers")
        if type(created_at_ms) is not int or type(expires_at_ms) is not int or not 0 <= created_at_ms < expires_at_ms:
            raise ValueError("callback confirmation requires a finite positive window")
        self._binding = binding
        self._prompt_attempt_id = prompt_attempt_id
        self._expires_at_ms = expires_at_ms
        self._last_now_ms = created_at_ms
        self._last_sequence = -1
        self._last_event_ms = created_at_ms
        self._armed_at_ms: int | None = None
        self._terminal = False

    def invalidate(self) -> None:
        """Invalidate this window, e.g. because the participant hung up."""
        self._terminal = True

    def _fresh(self, event: Observation, now_ms: int) -> bool:
        if self._terminal:
            return False
        if type(now_ms) is not int or now_ms < self._last_now_ms or now_ms >= self._expires_at_ms:
            self.invalidate()
            return False
        self._last_now_ms = now_ms
        if event.binding != self._binding or event.trusted is not True:
            return False
        if (
            type(event.sequence) is not int
            or event.sequence <= self._last_sequence
            or type(event.at_ms) is not int
            or not self._last_event_ms <= event.at_ms <= now_ms
        ):
            return False
        self._last_sequence = event.sequence
        self._last_event_ms = event.at_ms
        return True

    def observe_playout(self, event: PlayoutObservation, *, now_ms: int) -> bool:
        """Arm once, only after a completed uninterrupted prompt observation."""
        if not self._fresh(event, now_ms):
            return False
        if event.prompt_attempt_id != self._prompt_attempt_id:
            return False
        if self._armed_at_ms is not None or event.completed is not True or event.interrupted is not False:
            self.invalidate()
            return False
        self._armed_at_ms = event.at_ms
        return True

    def observe_digit(self, event: DigitObservation, *, now_ms: int) -> Decision | None:
        """Accept only exact 1/2 digits observed strictly after the armed prompt."""
        if not self._fresh(event, now_ms) or self._armed_at_ms is None or event.at_ms <= self._armed_at_ms:
            return None
        decision = Decision.CONFIRM if event.digit == "1" else Decision.DECLINE if event.digit == "2" else None
        if decision is not None:
            self.invalidate()
        return decision

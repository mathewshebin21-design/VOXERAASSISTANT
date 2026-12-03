"""Fictional observations only, no SIP adapter or microphone."""

from dataclasses import replace

import pytest

from voxera_worker.callback_confirmation import (
    Binding,
    CallbackConfirmation,
    Decision,
    DigitObservation,
    PlayoutObservation,
)

BOUND = Binding("synthetic-draft", "synthetic-call", "synthetic-participant")
PROMPT = "synthetic-confirmation-prompt-attempt"
PLAYOUT = PlayoutObservation(
    BOUND, sequence=10, at_ms=200, trusted=True, prompt_attempt_id=PROMPT, completed=True, interrupted=False
)
DIGIT = DigitObservation(BOUND, sequence=11, at_ms=210, trusted=True, digit="1")


def window() -> CallbackConfirmation:
    return CallbackConfirmation(BOUND, prompt_attempt_id=PROMPT, created_at_ms=100, expires_at_ms=300)


@pytest.mark.parametrize(("digit", "decision"), [("1", Decision.CONFIRM), ("2", Decision.DECLINE)])
def test_exact_fresh_digit_is_terminal(digit, decision):
    state = window()
    assert state.observe_playout(PLAYOUT, now_ms=201)
    assert state.observe_digit(replace(DIGIT, digit=digit), now_ms=211) is decision
    assert state.observe_digit(replace(DIGIT, sequence=12, at_ms=220), now_ms=221) is None


@pytest.mark.parametrize("field", ["draft_id", "call_id", "participant_id"])
def test_other_binding_neither_arms_nor_confirms(field):
    other = replace(BOUND, **{field: "different-fictional-id"})
    state = window()
    assert not state.observe_playout(replace(PLAYOUT, binding=other), now_ms=201)
    assert state.observe_playout(PLAYOUT, now_ms=201)
    assert state.observe_digit(replace(DIGIT, binding=other), now_ms=211) is None
    assert state.observe_digit(DIGIT, now_ms=211) is Decision.CONFIRM


@pytest.mark.parametrize(
    "changes",
    [{"trusted": False}, {"completed": False}, {"interrupted": True}, {"at_ms": 202}],
)
def test_ineligible_playout_never_arms(changes):
    state = window()
    assert not state.observe_playout(replace(PLAYOUT, **changes), now_ms=201)
    assert state.observe_digit(DIGIT, now_ms=211) is None


def test_prearm_digit_and_old_observations_never_confirm():
    state = window()
    early = replace(DIGIT, sequence=9, at_ms=190)
    assert state.observe_digit(early, now_ms=191) is None
    assert state.observe_playout(PLAYOUT, now_ms=201)
    assert state.observe_digit(early, now_ms=211) is None
    assert state.observe_digit(replace(DIGIT, sequence=10), now_ms=211) is None
    assert state.observe_digit(replace(DIGIT, at_ms=200), now_ms=211) is None
    assert state.observe_digit(replace(DIGIT, sequence=12), now_ms=211) is Decision.CONFIRM


@pytest.mark.parametrize("digit", ["yes", "12", " 1", "１", "", "*", "#"])
def test_digit_must_be_exact_and_trusted(digit):
    state = window()
    assert state.observe_playout(PLAYOUT, now_ms=201)
    assert state.observe_digit(replace(DIGIT, trusted=False), now_ms=211) is None
    assert state.observe_digit(replace(DIGIT, digit=digit), now_ms=211) is None
    assert state.observe_digit(DIGIT, now_ms=211) is None  # reusing a consumed observation is not fresh
    assert state.observe_digit(replace(DIGIT, sequence=12, at_ms=220), now_ms=221) is Decision.CONFIRM


def test_window_expires_at_boundary_without_resurrection():
    state = window()
    assert state.observe_playout(PLAYOUT, now_ms=201)
    assert state.observe_digit(DIGIT, now_ms=300) is None
    assert state.observe_digit(DIGIT, now_ms=211) is None


def test_hangup_or_draft_replacement_invalidates_window():
    state = window()
    assert state.observe_playout(PLAYOUT, now_ms=201)
    state.invalidate()
    assert state.observe_digit(DIGIT, now_ms=211) is None


def test_second_playout_requires_new_draft():
    state = window()
    assert state.observe_playout(PLAYOUT, now_ms=201)
    assert not state.observe_playout(replace(PLAYOUT, sequence=11, at_ms=205), now_ms=206)
    assert state.observe_digit(replace(DIGIT, sequence=12), now_ms=211) is None


def test_same_call_unrelated_playout_does_not_arm_window():
    state = window()
    unrelated = replace(PLAYOUT, prompt_attempt_id="synthetic-other-prompt")
    assert not state.observe_playout(unrelated, now_ms=201)
    assert state.observe_digit(DIGIT, now_ms=211) is None
    assert state.observe_playout(replace(PLAYOUT, sequence=12, at_ms=220), now_ms=221)
    assert state.observe_digit(replace(DIGIT, sequence=13, at_ms=230), now_ms=231) is Decision.CONFIRM


def test_unrelated_audio_after_expected_playout_does_not_disarm_it():
    state = window()
    assert state.observe_playout(PLAYOUT, now_ms=201)
    unrelated = replace(PLAYOUT, prompt_attempt_id="synthetic-other-prompt", sequence=11, at_ms=205)
    assert not state.observe_playout(unrelated, now_ms=206)
    assert state.observe_digit(replace(DIGIT, sequence=12), now_ms=211) is Decision.CONFIRM


def test_clock_rewind_after_rejected_input_invalidates_the_window():
    state = window()
    assert state.observe_playout(PLAYOUT, now_ms=201)
    assert state.observe_digit(replace(DIGIT, trusted=False), now_ms=260) is None
    assert state.observe_digit(DIGIT, now_ms=250) is None
    assert state.observe_digit(replace(DIGIT, sequence=12, at_ms=270), now_ms=271) is None


def test_clock_rewind_between_observation_types_cannot_arm_window():
    state = window()
    assert state.observe_digit(replace(DIGIT, trusted=False), now_ms=240) is None
    assert not state.observe_playout(PLAYOUT, now_ms=230)
    assert not state.observe_playout(replace(PLAYOUT, sequence=12, at_ms=250), now_ms=251)


@pytest.mark.parametrize("changes", [{"completed": False}, {"interrupted": True}])
def test_failed_expected_playout_cannot_be_reopened(changes):
    state = window()
    assert not state.observe_playout(replace(PLAYOUT, **changes), now_ms=201)
    assert not state.observe_playout(replace(PLAYOUT, sequence=11, at_ms=205), now_ms=206)
    assert state.observe_digit(replace(DIGIT, sequence=12), now_ms=211) is None


def test_higher_sequence_with_older_media_occurrence_is_not_fresh():
    state = window()
    assert state.observe_playout(PLAYOUT, now_ms=201)
    assert state.observe_digit(replace(DIGIT, digit="0", at_ms=220), now_ms=221) is None
    # This digit is after playout and its arrival is newer, but it occurred
    # before the already observed input on this same media timeline.
    assert state.observe_digit(replace(DIGIT, sequence=12), now_ms=230) is None
    assert state.observe_digit(replace(DIGIT, sequence=13, at_ms=232), now_ms=233) is Decision.CONFIRM

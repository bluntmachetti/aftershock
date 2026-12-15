"""Named prompt sets: the default is the recorded one, and a named one reaches the model."""

from __future__ import annotations

import pytest

from aftershock.enterprise import constants as C
from aftershock.enterprise_llm import (
    controller_plan,
    intended_controllers,
    live_seats,
    prompt_set_sha256,
)
from aftershock.enterprise_llm.prompts import (
    DEPENDENCY_EXPLAINED,
    DEPENDENCY_SENTENCE,
    PROMPT_SETS,
    STANDARD,
    full_system_prompt,
    prompt_sha256,
)
from aftershock.llm.provider import MockProvider

# As recorded in bench/live/order-release-pilot.
RECORDED_SET = "89b6ecec6fcec4702cef6df5210305f3935371f505752df477cfbbe5d16b9d9d"
RECORDED_SEATS = {
    "application": "cee1ba12d3b33dd79b8f48d1a877cc039411e157e0eb5e0d0cc3233a7e5c2b33",
    "incident_command": "433e4981d1712f7c4447ca99474f09b252e6def40a81328decd5ec22d09e773f",
}


def test_the_standard_set_is_the_one_the_pilot_recorded() -> None:
    assert prompt_set_sha256() == prompt_set_sha256(prompt_set=STANDARD) == RECORDED_SET
    for role, digest in RECORDED_SEATS.items():
        assert prompt_sha256(role) == digest
        assert prompt_sha256(role, prompt_set=STANDARD) == digest


@pytest.mark.parametrize("role", C.ROLES)
def test_the_explained_set_adds_one_sentence_and_nothing_else(role: str) -> None:
    standard = full_system_prompt(role)
    explained = full_system_prompt(role, prompt_set=DEPENDENCY_EXPLAINED)
    assert explained.count(DEPENDENCY_SENTENCE) == 1
    assert DEPENDENCY_SENTENCE not in standard
    assert explained.replace(" " + DEPENDENCY_SENTENCE, "") == standard


def test_sets_have_different_hashes() -> None:
    assert len({prompt_set_sha256(prompt_set=name) for name in PROMPT_SETS}) == len(PROMPT_SETS)


def test_an_unknown_set_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown prompt set"):
        full_system_prompt("application", prompt_set="friendlier")


def test_the_seat_its_plan_and_its_intent_carry_the_same_prompt() -> None:
    models = {"application": "m"}
    want = prompt_sha256("application", prompt_set=DEPENDENCY_EXPLAINED)
    seat = live_seats(models, models, MockProvider([]),
                      prompt_set=DEPENDENCY_EXPLAINED)["application"]
    assert seat.controller_record()["prompt_sha256"] == want
    assert controller_plan(models, prompt_set=DEPENDENCY_EXPLAINED)[
        "application"]["prompt_sha256"] == want
    assert intended_controllers(models, protocol="society-protocol/2",
                                prompt_set=DEPENDENCY_EXPLAINED)[
        "application"]["prompt_sha256"] == want

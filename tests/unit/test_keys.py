from __future__ import annotations

import pytest

from operator_agent.domain.enums import ActionType
from operator_agent.domain.keys import MAX_KEY_LENGTH, meaning_key


def test_same_meaning_gives_the_same_key() -> None:
    first = meaning_key(ActionType.SEND_MAIL, "person-42", "followup", 2)
    second = meaning_key(ActionType.SEND_MAIL, "person-42", "followup", 2)
    assert first == second == "send_mail:person-42:followup:2"


def test_a_different_step_gives_a_different_key() -> None:
    assert meaning_key(ActionType.SEND_MAIL, "p", "followup", 1) != meaning_key(
        ActionType.SEND_MAIL, "p", "followup", 2
    )


def test_a_different_action_gives_a_different_key() -> None:
    assert meaning_key(ActionType.SEND_MAIL, "p", 1) != meaning_key(ActionType.BOOK_CALL, "p", 1)


def test_spacing_and_case_do_not_change_the_key() -> None:
    assert meaning_key(ActionType.SEND_MAIL, " Jonas Pike ", "First") == meaning_key(
        ActionType.SEND_MAIL, "jonas pike", "first"
    )


def test_a_long_key_is_shortened_but_stays_distinct() -> None:
    first = meaning_key(ActionType.SEND_MAIL, "a" * 400, "x")
    second = meaning_key(ActionType.SEND_MAIL, "a" * 400, "y")
    assert len(first) <= MAX_KEY_LENGTH
    assert first != second


@pytest.mark.parametrize("parts", [(), ("",), ("  ",), ("!!!",)])
def test_an_empty_part_is_refused(parts: tuple[object, ...]) -> None:
    with pytest.raises(ValueError):
        meaning_key(ActionType.SEND_MAIL, *parts)

"""Finding prices and discounts in text a model wrote."""

from __future__ import annotations

from decimal import Decimal

import pytest

from operator_agent.outbox import money


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("The price is $400 per accepted change.", ["400"]),
        ("That is 400 USD, or 900 dollars for the pilot.", ["400", "900"]),
        ("USD 1,200.50 in total", ["1200.50"]),
        ("about $1.2k a month", ["1200.0"]),
        ("US$350 would work", ["350"]),
        ("It scored 95 out of 100 and released at 85% of its checks.", []),
        ("We have 3 changes and 2 weeks.", []),
    ],
)
def test_amounts_in_dollars_are_found(text: str, expected: list[str]) -> None:
    assert money.usd_amounts(text) == [Decimal(value) for value in expected]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("I can offer 10% off.", [10]),
        ("a discount of 15 percent", [15]),
        ("We could take 20% off the pilot.", [20]),
        ("a 5% discount for you", [5]),
        ("A version is released when 85% of its checks pass.", []),
        ("I have asked the owner about a discount.", []),
    ],
)
def test_only_percentages_tied_to_a_discount_count(text: str, expected: list[int]) -> None:
    assert money.discount_percentages(text) == expected


def test_free_offers_and_other_currencies_are_noticed() -> None:
    assert money.offers_something_free("The first change is free of charge.")
    assert money.offers_something_free("We can do a free pilot.")
    assert not money.offers_something_free("Feel free to reply whenever suits you.")
    assert money.names_other_currency("That would be €350.")
    assert money.names_other_currency("400 euros")
    assert not money.names_other_currency("400 USD")


def test_a_discounted_price() -> None:
    assert money.discounted(Decimal("900"), 10) == Decimal("810.00")
    assert money.same_amount(Decimal("810"), Decimal("810.00"))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Sure, forty dollars works for us.", ["40"]),
        ("That is four hundred dollars a change.", ["400"]),
        ("three hundred and fifty dollars", ["350"]),
        ("I can do three fifty dollars.", ["350"]),
        ("nine hundred bucks for the pilot", ["900"]),
        ("a hundred dollars", ["100"]),
        ("one thousand two hundred USD", ["1200"]),
        ("twenty-five dollars", ["25"]),
        ("between four hundred and nine hundred dollars", ["900"]),
        ("A pilot is three changes in two weeks.", []),
        ("One of our clients has four hundred rules.", []),
    ],
)
def test_amounts_written_in_words_are_found(text: str, expected: list[str]) -> None:
    assert money.usd_amounts(text) == [Decimal(value) for value in expected]


def test_number_words_become_figures() -> None:
    assert money.in_figures("four hundred and five") == "405"
    assert money.in_figures("four hundred and nine hundred") == "400 and 900"
    assert money.in_figures("two thousand") == "2000"
    assert money.in_figures("Nothing to change here.") == "Nothing to change here."


def test_discounts_and_currencies_in_words_are_found() -> None:
    assert money.discount_percentages("I can take ten percent off.") == [10]
    assert money.discount_percentages("a discount of twenty percent") == [20]
    assert money.discount_percentages("You can have it half price.") == [50]
    assert money.names_other_currency("three hundred euros")


@pytest.mark.parametrize(
    "text",
    [
        "The first change is free.",
        "The pilot comes free with the audit.",
        "We will waive the fee.",
        "I won't charge you for the first one.",
        "That one is on the house.",
        "It comes at no extra cost.",
    ],
)
def test_more_ways_of_giving_something_away(text: str) -> None:
    assert money.offers_something_free(text)


@pytest.mark.parametrize(
    "text",
    [
        "Feel free to ask me anything.",
        "Dana is free on Tuesday at 10.",
        "The 10:00 slot is free this week.",
        "Are you free for a call tomorrow?",
    ],
)
def test_ordinary_uses_of_free_are_left_alone(text: str) -> None:
    assert not money.offers_something_free(text)

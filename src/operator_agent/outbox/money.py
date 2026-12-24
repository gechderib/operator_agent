"""Reading prices and discounts out of free text.

A model writes the body of a message, and it can write a price the owner never
set. So the policy check does not rely on what the agent declares: it finds
every amount of money in the text and compares it with the product entry.

This is a net with a known mesh, not a proof. It catches figures written as
money ("$350", "350 USD", "350 dollars"), the same written in words ("three
hundred and fifty dollars", "forty bucks"), a percentage tied to a discount,
and the common ways of offering something for free. It cannot catch a price
that is only implied ("the same as last time", "whatever you paid before").
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

_NUMBER = r"\d[\d,]*(?:\.\d+)?"
_USD = re.compile(
    rf"(?:US\$|\$|\bUSD)\s?(?P<a>{_NUMBER})\s?(?P<ak>[kK]\b)?"
    rf"|(?P<b>{_NUMBER})\s?(?P<bk>[kK])?\s?(?:USD|US dollars?|dollars?|bucks)\b",
    re.IGNORECASE,
)
_OTHER_CURRENCY = re.compile(
    rf"[€£¥]\s?{_NUMBER}|{_NUMBER}\s?(?:EUR|GBP|euros?|pounds?|birr|ETB)\b", re.IGNORECASE
)
_DISCOUNT_PCT = re.compile(
    r"(?P<a>\d{1,3})\s?(?:%|percent)\s?(?:off|discount|reduction|cheaper|less)"
    r"|(?:discount|reduction|rebate)\s(?:of|by)\s(?:up\sto\s)?(?P<b>\d{1,3})\s?(?:%|percent)"
    r"|(?:take|knock)\s(?P<c>\d{1,3})\s?(?:%|percent)\soff",
    re.IGNORECASE,
)
_HALF = re.compile(r"\bhalf[\s-](?:price|off)\b|\bhalf the price\b", re.IGNORECASE)
# "free" alone is too common to refuse ("feel free", "I am free on Tuesday"), so
# each pattern is a way of saying that something costs nothing.
_FREE = re.compile(
    r"\bfor free\b|\bfree of (?:charge|cost)\b"
    r"|\b(?:at|with|without) (?:no|any) (?:extra |additional )?(?:charge|cost)\b"
    r"|\bno (?:extra |additional )?(?:charge|cost)\b"
    r"|\bfree (?:pilot|trial|change|audit|run|work|month|week|sample)"
    r"|\b(?:is|are|be|comes?|it's) (?:completely |totally |entirely )?free\b"
    r"(?! (?:to|on|at|for a|this|next|today|tomorrow|from|until|after|before|between)\b)"
    r"|\bon the house\b|\bcomplimentary\b|\bgratis\b|\bwaiv(?:e|es|ed|ing)\b"
    r"|\b(?:won't|will not|wouldn't|would not|not going to) (?:charge|bill)\b",
    re.IGNORECASE,
)

_SMALL = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fourty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}  # fmt: skip
_SCALE = {"hundred": 100, "thousand": 1000}
_WORD = "|".join([*_SMALL, *_SCALE])
_A_SCALE = re.compile(r"\ban?\s+(?=(?:hundred|thousand)\b)", re.IGNORECASE)
_WORD_RUN = re.compile(rf"\b(?:{_WORD})(?:(?:\s+and\s+|[\s-]+)(?:{_WORD}))*\b", re.IGNORECASE)


def _numbers_in(tokens: list[str]) -> list[int]:
    """The numbers a run of number words spells, in order. "four hundred and
    nine hundred" is two numbers, and "three fifty" is 350, as people say it."""
    numbers: list[int] = []
    total = current = 0
    open_ = False

    def close() -> None:
        nonlocal total, current, open_
        if open_:
            numbers.append(total + current)
        total = current = 0
        open_ = False

    for index, token in enumerate(tokens):
        if token == "and":
            rest = [t for t in tokens[index + 1 :] if t != "and"]
            after = next((t for t in rest if t in _SCALE), None)
            small_first = bool(rest) and rest[0] in _SMALL
            # "and" joins only a tail below a hundred: "four hundred and five".
            if not small_first or current % 100 or (after and rest.index(after) <= 2):
                close()
            continue
        if token in _SCALE:
            if token == "hundred":
                if current >= 100:
                    close()
                current = max(current, 1) * 100
            else:
                total += max(current, 1) * 1000
                current = 0
            open_ = True
            continue
        value = _SMALL[token]
        tail = current % 100
        if tail == 0:
            current += value
        elif 1 <= current <= 9 and value >= 20:
            current = current * 100 + value  # "three fifty"
        elif tail >= 20 and tail % 10 == 0 and value <= 9:
            current += value  # "twenty five"
        else:
            close()
            current = value
        open_ = True
    close()
    return numbers


def in_figures(text: str) -> str:
    """The text with numbers written in words turned into figures, so the
    patterns below see "40 dollars" where the text says "forty dollars"."""

    def figures(match: re.Match[str]) -> str:
        tokens = re.findall(r"[a-z]+", match.group(0).lower())
        return " and ".join(str(number) for number in _numbers_in(tokens))

    return _WORD_RUN.sub(figures, _A_SCALE.sub("one ", text))


def _decimal(text: str, thousand: str | None) -> Decimal | None:
    try:
        value = Decimal(text.replace(",", ""))
    except InvalidOperation:
        return None
    return value * 1000 if thousand else value


def usd_amounts(text: str) -> list[Decimal]:
    """Every amount of US dollars, written as a figure or in words, in order."""
    found: list[Decimal] = []
    for match in _USD.finditer(in_figures(text)):
        raw = match.group("a") or match.group("b")
        value = _decimal(raw, match.group("ak") or match.group("bk"))
        if value is not None:
            found.append(value)
    return found


def names_other_currency(text: str) -> bool:
    return _OTHER_CURRENCY.search(in_figures(text)) is not None


def discount_percentages(text: str) -> list[int]:
    """Every percentage the text ties to a discount."""
    found = [
        int(match.group("a") or match.group("b") or match.group("c"))
        for match in _DISCOUNT_PCT.finditer(in_figures(text))
    ]
    return found + [50 for _ in _HALF.finditer(text)]


def offers_something_free(text: str) -> bool:
    return _FREE.search(text) is not None


def discounted(price: Decimal, pct: int) -> Decimal:
    return (price * (Decimal(100) - Decimal(pct)) / Decimal(100)).quantize(Decimal("0.01"))


def same_amount(a: Decimal, b: Decimal) -> bool:
    return a.quantize(Decimal("0.01")) == b.quantize(Decimal("0.01"))

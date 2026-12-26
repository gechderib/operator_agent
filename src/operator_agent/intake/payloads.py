"""Reading what an event carries.

The operator contract fixes an event's envelope (id, kind, time) and leaves
its payload open. So each reader here looks for a value under the names a
service is likely to use, and returns None when the essential part is
missing. Nothing in a payload is trusted: sizes are capped, and a field of
the wrong type is treated as absent.

When the practice run shows the real field names, they go at the front of
the lists below; nothing else has to change.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

MAX_BODY = 20_000
MAX_LINE = 300
_ADDRESS = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

_YES = frozenset({"approved", "approve", "yes", "accepted", "accept", "granted", "allow", "ok"})
_NO = frozenset({"refused", "refuse", "rejected", "reject", "denied", "deny", "declined", "no"})


def _inner(payload: dict[str, Any], *names: str) -> dict[str, Any]:
    """The part of a payload that holds the thing itself, if it is nested."""
    for name in names:
        value = payload.get(name)
        if isinstance(value, dict):
            return {**payload, **value}
    return payload


def _text(source: dict[str, Any], names: tuple[str, ...], limit: int = MAX_LINE) -> str | None:
    for name in names:
        value = source.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()[:limit]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
    return None


def _address(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("address") or value.get("email") or value.get("mail")
    if isinstance(value, list) and value:
        return _address(value[0])
    if not isinstance(value, str):
        return None
    found = _ADDRESS.search(value)
    return found.group(0).lower() if found else None


# --- mail -----------------------------------------------------------------------------


@dataclass(frozen=True)
class InboundMail:
    sender: str
    body: str
    subject: str = ""
    thread_ref: str | None = None
    message_ref: str | None = None
    # A market may name the sender and their team by its own ids, with no address.
    person_ref: str | None = None
    lead_ref: str | None = None


def read_mail(payload: dict[str, Any]) -> InboundMail | None:
    source = _inner(payload, "mail", "message", "email")
    sender = None
    for name in ("from", "from_address", "sender", "from_email", "reply_from"):
        sender = _address(source.get(name))
        if sender:
            break
    person_ref = _text(source, ("from_person", "person_id", "persona_id", "from_person_id"))
    lead_ref = _text(source, ("lead_id", "prospect_id", "company_id", "account_id"))
    if sender is None and person_ref is None:
        return None
    return InboundMail(
        sender=sender or "",
        person_ref=person_ref,
        lead_ref=lead_ref,
        body=_text(source, ("body", "text", "body_text", "content", "plain"), MAX_BODY) or "",
        subject=_text(source, ("subject", "title")) or "",
        thread_ref=_text(source, ("thread_id", "thread_ref", "thread", "conversation_id")),
        message_ref=_text(source, ("message_id", "mail_id", "id", "ref")),
    )


# --- the owner's decision -------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    refs: tuple[str, ...]  # every value that might name the approval, most likely first
    approved: bool
    edit: dict[str, Any] | None = None
    note: str = ""


def read_decision(payload: dict[str, Any]) -> Decision | None:
    source = _inner(payload, "approval", "decision", "request")
    approved: bool | None = None
    if isinstance(source.get("approved"), bool):
        approved = source["approved"]
    else:
        word = (_text(source, ("decision", "status", "outcome", "result", "answer")) or "").lower()
        if word in _YES:
            approved = True
        elif word in _NO:
            approved = False
    if approved is None:
        return None
    refs = [
        value
        for name in (
            "approval_id", "approval_ref", "request_id", "ref", "id",
            "idempotency_key", "key", "action_id",
        )
        if (value := _text(source, (name,)))
    ]  # fmt: skip
    edit = next(
        (
            source[name]
            for name in ("edit", "edits", "edited", "changes", "changed")
            if isinstance(source.get(name), dict) and source[name]
        ),
        None,
    )
    return Decision(
        refs=tuple(dict.fromkeys(refs)),
        approved=approved,
        edit=edit,
        note=_text(source, ("note", "comment", "reason", "message"), 1_000) or "",
    )


# --- the owner changes a price or a rule ----------------------------------------------


@dataclass(frozen=True)
class OwnerEdit:
    """One thing the owner changed. ``kind`` is one of the kinds in
    ``registries.overlay``, or ``pause`` / ``resume``."""

    kind: str
    product_id: str | None = None
    value: dict[str, Any] = field(default_factory=dict)
    note: str = ""


def _number(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = Decimal(str(value).replace("$", "").replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() and number >= 0 else None


def read_owner_change(payload: dict[str, Any]) -> list[OwnerEdit]:
    """Every change in the payload that could be understood. A payload that
    names none comes back as one change of kind ``other``."""
    source = _inner(payload, "change", "changes", "update")
    product = _text(source, ("product_id", "product", "product_ref"), 64)
    note = _text(source, ("note", "reason", "why", "comment", "message"), 1_000) or ""
    found: list[OwnerEdit] = []

    def add(kind: str, value: dict[str, Any], *, for_product: bool = True) -> None:
        found.append(OwnerEdit(kind, product if for_product else None, value, note))

    # Named fields.
    if (pilot := _number(source.get("pilot_price_usd", source.get("pilot_price")))) is not None:
        add("pilot_price", {"price_usd": str(pilot)})
    if (price := _number(source.get("price_usd", source.get("unit_price_usd")))) is not None:
        add("price", {"price_usd": str(price)})
    if (pct := _number(source.get("max_discount_pct", source.get("max_discount")))) is not None:
        add("max_discount", {"pct": int(pct)})
    outreach = {
        name: int(number)
        for name in ("max_unanswered", "min_gap_days")
        if (number := _number(source.get(name))) is not None
    }
    if outreach:
        add("outreach", outreach, for_product=False)
    if isinstance(source.get("paused"), bool):
        add("pause" if source["paused"] else "resume", {}, for_product=False)

    # Amounts in cents, as a market's CRM writes them: new_pilot_price_cents: 450000.
    for name, raw in source.items():
        in_cents = re.fullmatch(r"(?:new_)?(?P<what>[a-z_]*price[a-z_]*)_cents", str(name))
        amount = _number(raw) if in_cents else None
        if in_cents is None or amount is None:
            continue
        if re.match(r"(?:old|previous|prior|former|was)_", str(name)):
            continue  # what the price used to be is not the price
        kind = "pilot_price" if "pilot" in in_cents.group("what") else "price"
        if not any(edit.kind == kind for edit in found):
            add(kind, {"price_usd": str(amount / 100)})

    # "field: price, value: 450" style.
    what = (_text(source, ("field", "what", "target", "setting", "type")) or "").lower()
    new = source.get("new_value", source.get("value", source.get("new", source.get("to"))))
    if what and not found:
        number = _number(new)
        compact = re.sub(r"[^a-z]+", "_", what).strip("_")
        if number is not None and "pilot" in compact and "price" in compact:
            add("pilot_price", {"price_usd": str(number)})
        elif number is not None and "discount" in compact:
            add("max_discount", {"pct": int(number)})
        elif number is not None and "price" in compact:
            add("price", {"price_usd": str(number)})
        elif number is not None and compact in ("max_unanswered", "min_gap_days"):
            add("outreach", {compact: int(number)}, for_product=False)
        elif compact in ("pause", "paused", "stop"):
            add("resume" if new is False else "pause", {}, for_product=False)
        elif compact in ("resume", "resumed"):
            add("resume", {}, for_product=False)
        elif compact in ("status", "product_status") and isinstance(new, str):
            add("product_status", {"status": new.strip().lower()})

    # "forget: {prospect_ref: ...}" or "forget: {person_ref: ...}": the owner asks
    # that what is recorded about a team or a person be removed.
    asked = source.get("forget")
    if isinstance(asked, str) and asked.strip():
        asked = {"prospect_ref": asked.strip()}
    if isinstance(asked, dict):
        who = {
            name: str(asked[name])[:200]
            for name in ("prospect_ref", "person_ref")
            if isinstance(asked.get(name), str) and asked[name].strip()
        }
        if who:
            add("forget", who, for_product=False)

    rule = _text(source, ("new_rule", "rule", "rule_text", "text", "instruction"), 2_000)
    if rule:
        add("rule", {"text": rule, "rule_id": _text(source, ("rule_id",), 16)})
        # "... for companies under 10 people without explicit written approval":
        # a number code can hold to, as well as words for the agents to read.
        small = _SMALL_TEAM.search(rule)
        if small and re.search(r"\bapprov", rule, re.IGNORECASE):
            add("small_team", {"under": int(small.group("n"))}, for_product=False)
    size = _number(source.get("min_free_company_size"))
    if size is not None and not any(edit.kind == "small_team" for edit in found):
        add("small_team", {"under": int(size)}, for_product=False)
    if not found:
        # Kept whole so nothing the owner said is lost, and applied to nothing.
        add("other", {"payload": _bounded(payload)})
    return found


_SMALL_TEAM = re.compile(
    r"\b(?:compan(?:y|ies)|teams?|accounts?|organi[sz]ations?|firms?|customers?)\s+"
    r"(?:under|below|smaller than|of (?:fewer|less) than|with (?:fewer|less) than)\s+"
    r"(?P<n>\d{1,6})\b",
    re.IGNORECASE,
)


def _bounded(value: Any, depth: int = 0) -> Any:
    """A copy small enough to store: short strings, few keys, shallow."""
    if isinstance(value, str):
        return value[:500]
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    if depth >= 3:
        return "..."
    if isinstance(value, dict):
        return {str(k)[:64]: _bounded(v, depth + 1) for k, v in list(value.items())[:20]}
    if isinstance(value, list):
        return [_bounded(item, depth + 1) for item in value[:20]]
    return str(value)[:100]


# --- a call or an order changed -------------------------------------------------------


@dataclass(frozen=True)
class StatusUpdate:
    refs: tuple[str, ...]
    status: str  # lower case, as the service wrote it
    detail: str = ""


def _status_update(
    payload: dict[str, Any], inner: tuple[str, ...], ref_names: tuple[str, ...]
) -> StatusUpdate | None:
    source = _inner(payload, *inner)
    status = _text(source, ("status", "state", "outcome"), 64)
    refs = [value for name in ref_names if (value := _text(source, (name,)))]
    if status is None or not refs:
        return None
    return StatusUpdate(
        refs=tuple(dict.fromkeys(refs)),
        status=status.lower().replace(" ", "_").replace("-", "_"),
        detail=_text(source, ("detail", "details", "note", "message", "summary"), 2_000) or "",
    )


def read_call_update(payload: dict[str, Any]) -> StatusUpdate | None:
    return _status_update(
        payload,
        ("call", "booking", "event"),
        ("call_id", "booking_id", "call_ref", "booking_ref", "ref", "id", "idempotency_key"),
    )


def read_delivery_update(payload: dict[str, Any]) -> StatusUpdate | None:
    return _status_update(
        payload,
        ("order", "delivery"),
        ("order_id", "order_ref", "delivery_id", "ref", "id", "idempotency_key"),
    )

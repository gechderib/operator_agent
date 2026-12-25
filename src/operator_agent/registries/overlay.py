"""The owner's changes during a run, laid over the registry entries.

A registry file says what the owner set before the run. Partway through, the
owner may change a price or a limit. The change is stored as a row, and these
functions give the entry as it stands *now*: the file, with every change
applied in the order it was made. Nothing here reads a file or a database.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from operator_agent.domain.enums import ProductStatus
from operator_agent.registries.owner import Owner
from operator_agent.registries.product import Product

PRICE = "price"
PILOT_PRICE = "pilot_price"
MAX_DISCOUNT = "max_discount"
PRODUCT_STATUS = "product_status"
OUTREACH = "outreach"
SMALL_TEAM = "small_team"  # teams under a size need the owner's yes
RULE = "rule"  # free text: kept for the agents to read; code cannot apply it
MARKET_PRODUCT = "market_product"  # a whole product entry, read from a market's owner brief
OTHER = "other"  # not understood: kept whole, applied to nothing

APPLIED_BY_CODE = frozenset(
    {PRICE, PILOT_PRICE, MAX_DISCOUNT, PRODUCT_STATUS, OUTREACH, SMALL_TEAM}
)


@dataclass(frozen=True)
class Override:
    kind: str
    product_id: str | None
    value: dict[str, Any]


def _money(value: Any) -> Decimal | None:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def _percent(value: Any) -> int | None:
    try:
        pct = int(value)
    except (TypeError, ValueError):
        return None
    return pct if 0 <= pct <= 100 else None


def product_with(product: Product, overrides: Iterable[Override]) -> Product:
    """The product as it stands after the owner's changes."""
    offer = product.offer
    status = product.status
    for change in overrides:
        if change.product_id not in (None, product.id):
            continue
        if change.kind == PRICE and change.product_id == product.id:
            price = _money(change.value.get("price_usd"))
            if price is not None:
                offer = offer.model_copy(update={"price_usd": price})
        elif change.kind == PILOT_PRICE and change.product_id == product.id:
            price = _money(change.value.get("price_usd"))
            if price is not None and offer.pilot is not None:
                offer = offer.model_copy(
                    update={"pilot": offer.pilot.model_copy(update={"price_usd": price})}
                )
        elif change.kind == MAX_DISCOUNT:
            pct = _percent(change.value.get("pct"))
            if pct is not None:
                offer = offer.model_copy(update={"max_discount_pct": pct})
        elif change.kind == PRODUCT_STATUS and change.product_id == product.id:
            try:
                status = ProductStatus(str(change.value.get("status")))
            except ValueError:
                continue
    if offer is product.offer and status is product.status:
        return product
    return product.model_copy(update={"offer": offer, "status": status})


def owner_with(owner: Owner, overrides: Iterable[Override]) -> Owner:
    """The owner's limits as they stand after the owner's changes."""
    approves = owner.approves
    limits = owner.outreach_limits
    for change in overrides:
        if change.kind == MAX_DISCOUNT and change.product_id is None:
            pct = _percent(change.value.get("pct"))
            if pct is not None:
                approves = approves.model_copy(update={"max_discount_pct": pct})
        elif change.kind == SMALL_TEAM:
            try:
                under = int(change.value.get("under"))
            except (TypeError, ValueError):
                continue
            if 0 <= under <= 100_000:
                approves = approves.model_copy(update={"small_team_under": under})
        elif change.kind == OUTREACH:
            update: dict[str, int] = {}
            unanswered = _percent(change.value.get("max_unanswered"))
            gap = _percent(change.value.get("min_gap_days"))
            if unanswered is not None and 1 <= unanswered <= 10:
                update["max_unanswered"] = unanswered
            if gap is not None and gap <= 60:
                update["min_gap_days"] = gap
            if update:
                limits = limits.model_copy(update=update)
    if approves is owner.approves and limits is owner.outreach_limits:
        return owner
    return owner.model_copy(update={"approves": approves, "outreach_limits": limits})

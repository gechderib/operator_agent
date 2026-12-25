"""The owner and product entries as they stand now: the registry files with
the owner's changes during the run laid over them."""

from __future__ import annotations

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from operator_agent.db.tables import OwnerChange
from operator_agent.registries import Registries
from operator_agent.registries.overlay import (
    MARKET_PRODUCT,
    Override,
    owner_with,
    product_with,
)
from operator_agent.registries.owner import Owner
from operator_agent.registries.product import Product


async def overrides(db: AsyncSession, owner_id: str) -> list[Override]:
    """Every change this owner made, oldest first, so the newest wins."""
    rows = await db.scalars(
        select(OwnerChange)
        .where(OwnerChange.owner_id == owner_id)
        .order_by(OwnerChange.effective_at, OwnerChange.created_at, OwnerChange.source)
    )
    return [Override(row.kind, row.product_id, row.value) for row in rows]


async def owner_now(db: AsyncSession, registries: Registries, owner_id: str) -> Owner:
    return owner_with(registries.owner(owner_id), await overrides(db, owner_id))


async def product_now(
    db: AsyncSession, registries: Registries, owner_id: str, product_id: str | None
) -> Product | None:
    """The owner's product, or None if it is not theirs or does not exist."""
    changes = await overrides(db, owner_id)
    product = registries.products.get(product_id or "")
    if product is None:
        # Not in a registry file: a market's owner may have supplied it in their
        # brief. The newest copy is the entry, exactly as a file would be.
        supplied = [c for c in changes if c.kind == MARKET_PRODUCT and c.product_id == product_id]
        if supplied:
            try:
                product = Product.model_validate(supplied[-1].value)
            except ValidationError:
                product = None
    if product is None or product.owner != owner_id:
        return None
    return product_with(product, changes)


async def products_now(db: AsyncSession, registries: Registries, owner_id: str) -> list[Product]:
    """Every product this owner sells now: from the files and from a market."""
    changes = await overrides(db, owner_id)
    ids = {p.id for p in registries.products_of(owner_id)}
    ids |= {str(c.product_id) for c in changes if c.kind == MARKET_PRODUCT and c.product_id}
    found = [await product_now(db, registries, owner_id, product_id) for product_id in sorted(ids)]
    return [product for product in found if product is not None]

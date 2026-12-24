"""The owner and product entries as they stand now: the registry files with
the owner's changes during the run laid over them."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from operator_agent.db.tables import OwnerChange
from operator_agent.registries import Registries
from operator_agent.registries.overlay import Override, owner_with, product_with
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
    product = registries.products.get(product_id or "")
    if product is None or product.owner != owner_id:
        return None
    return product_with(product, await overrides(db, owner_id))

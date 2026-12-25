"""Everything one run of one agent works with. Built by the system from the
task; no part of it comes from the agent's own word."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from operator_agent.db.tables import Person, PipelineEntry, Prospect, RunSession, Task
from operator_agent.domain.enums import Mode, ProductStatus, SessionState
from operator_agent.outbox import effective
from operator_agent.registries import Agent, Owner, Product, Registries


@dataclass
class Env:
    db: AsyncSession
    registries: Registries
    mode: Mode
    owner_id: str
    owner: Owner  # with the owner's changes during the run applied
    agent: Agent
    task: Task
    now: datetime
    run: RunSession | None
    product: Product | None
    prospect: Prospect | None
    person: Person | None
    turn: int = 0

    @property
    def run_id(self) -> str | None:
        return self.run.run_id if self.run else None


async def build_env(
    db: AsyncSession, registries: Registries, mode: Mode, task: Task, *, turn: int = 0
) -> Env:
    owner_id = task.owner_id
    run = await db.scalar(
        select(RunSession)
        .where(RunSession.owner_id == owner_id, RunSession.start_answer["accepted"].as_boolean())
        .order_by((RunSession.state == SessionState.OPEN).desc(), RunSession.created_at.desc())
        .limit(1)
    )
    prospect = await db.get(Prospect, task.prospect_id) if task.prospect_id else None
    person = await db.get(Person, task.person_id) if task.person_id else None
    return Env(
        db=db,
        registries=registries,
        mode=mode,
        owner_id=owner_id,
        owner=await effective.owner_now(db, registries, owner_id),
        agent=registries.agent(task.agent),
        task=task,
        now=run.virtual_now if run else task.due_at,
        run=run,
        product=await _product(db, registries, task, prospect),
        prospect=prospect,
        person=person,
        turn=turn,
    )


async def _product(
    db: AsyncSession, registries: Registries, task: Task, prospect: Prospect | None
) -> Product | None:
    """The product a task is about: the one it names, else the one this
    prospect is in the pipeline for, else the owner's first live product."""
    product_id = (task.payload or {}).get("product_id")
    if product_id is None and prospect is not None:
        product_id = await db.scalar(
            select(PipelineEntry.product_id)
            .where(
                PipelineEntry.owner_id == task.owner_id, PipelineEntry.prospect_id == prospect.id
            )
            .order_by(PipelineEntry.state_changed_at.desc())
            .limit(1)
        )
    if product_id is None:
        every = await effective.products_now(db, registries, task.owner_id)
        live = [p for p in every if p.status is ProductStatus.LIVE]
        # In a market run the products are the market owner's, not the files'.
        supplied = [p for p in live if p.id not in registries.products]
        product_id = (supplied or live)[0].id if live else None
    return await effective.product_now(db, registries, task.owner_id, product_id)

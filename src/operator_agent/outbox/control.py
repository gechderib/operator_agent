"""The kill switch, and the one question every writer asks before acting.

Two things can close the road out:

* the owner's pause (a row in ``control_flags``, for one owner or for all);
* the run: no run open, or the run was stopped through the front door.

Both are read from the database at the moment of acting, inside the
transaction that claims the action. Nothing caches the answer, so a pause
takes effect on the very next action even if a worker is mid-loop.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from operator_agent.db.tables import GLOBAL_OWNER, ControlFlag, RunSession
from operator_agent.domain.enums import SessionState


@dataclass(frozen=True)
class Gate:
    open: bool
    reason: str = ""
    run_id: str | None = None


async def _set(db: AsyncSession, owner_id: str, *, paused: bool, reason: str, at: datetime) -> None:
    values = {"paused": paused, "reason": reason, "changed_at": at}
    await db.execute(
        insert(ControlFlag)
        .values(owner_id=owner_id, **values)
        .on_conflict_do_update(index_elements=[ControlFlag.owner_id], set_=values)
    )


async def pause(db: AsyncSession, owner_id: str, *, reason: str, at: datetime) -> None:
    """Close the road out for one owner. Use ``GLOBAL_OWNER`` to close it for all."""
    await _set(db, owner_id, paused=True, reason=reason, at=at)


async def resume(db: AsyncSession, owner_id: str, *, reason: str, at: datetime) -> None:
    await _set(db, owner_id, paused=False, reason=reason, at=at)


async def paused_reason(db: AsyncSession, owner_id: str) -> str | None:
    """Why the owner's work is paused, or None if it is not."""
    flag = await db.scalar(
        select(ControlFlag)
        .where(ControlFlag.owner_id.in_((owner_id, GLOBAL_OWNER)), ControlFlag.paused)
        .order_by(ControlFlag.owner_id)  # "*" sorts first: a global pause is named first
        .limit(1)
    )
    if flag is None:
        return None
    scope = "everything is paused" if flag.owner_id == GLOBAL_OWNER else "the owner paused"
    return f"{scope}: {flag.reason}" if flag.reason else scope


async def writing_gate(db: AsyncSession, owner_id: str) -> Gate:
    """May anything be written to the world for this owner, right now?"""
    reason = await paused_reason(db, owner_id)
    if reason is not None:
        return Gate(open=False, reason=reason)
    run = await db.scalar(
        select(RunSession)
        .where(RunSession.owner_id == owner_id, RunSession.start_answer["accepted"].as_boolean())
        .order_by((RunSession.state == SessionState.OPEN).desc(), RunSession.created_at.desc())
        .limit(1)
    )
    if run is None:
        return Gate(open=False, reason="no run is open")
    if run.state is not SessionState.OPEN:
        return Gate(open=False, reason=f"the run is {run.state.value}", run_id=run.run_id)
    return Gate(open=True, run_id=run.run_id)

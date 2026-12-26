"""The executor: one loop that runs any agent record.

There is no code per agent. An agent is a registry entry (instructions, model
route, tools, context recipe), and this loop runs whichever one a task names:

    assemble   build the context from the agent's recipe            (context.py)
    think      one model call; the answer is one requested step     (protocol.py)
    act        check the step against the agent's grants, run it    (tools.py)
               ... think and act repeat until the agent is done
               or its turns run out
    finish     close the run and report

The loop is a LangGraph graph, checkpointed after every node under the task's
id. If the process stops mid-way, running the task again continues from the
last checkpoint instead of starting over, and every tool is safe to repeat.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from operator_agent.agents import protocol
from operator_agent.agents.context import assemble
from operator_agent.agents.env import Env, build_env
from operator_agent.agents.tools import Review, Tool, ToolError, build_tools, plannable_kinds
from operator_agent.db import unit_of_work
from operator_agent.db.tables import Task, TraceStep
from operator_agent.domain.enums import Mode
from operator_agent.models import Message, ModelCall, ModelUnavailable, Router
from operator_agent.registries import Registries

log = logging.getLogger(__name__)
MAX_RESULT_CHARS = 3_000


class OverBudget(Exception):
    """The agent has spent what its registry entry allows for the day."""


class State(TypedDict, total=False):
    task_id: str
    system: str
    messages: list[dict[str, str]]
    turn: int
    done: bool
    summary: str
    tools_used: list[str]
    stopped_because: str


@dataclass(frozen=True)
class Outcome:
    summary: str
    turns: int
    tools_used: tuple[str, ...]
    stopped_because: str  # "done", "turns", or why it could not go on


KEPT_WHOLE = 4  # the last two steps and their results


def compact_steps(
    messages: list[dict[str, str]], budget_tokens: int
) -> tuple[list[dict[str, str]], int]:
    """Compaction inside one task. When the steps so far outgrow their share
    of the context, all but the last two are folded into one short note at
    the start. Returns the messages to send and how many were folded."""
    size = sum(len(m["content"]) for m in messages) // 4
    if size <= budget_tokens or len(messages) <= KEPT_WHOLE + 2:
        return messages, 0
    tail = messages[-KEPT_WHOLE:]
    if tail[0]["role"] != "assistant":
        return messages, 0
    middle = messages[1:-KEPT_WHOLE]
    lines = [
        ("you: " if m["role"] == "assistant" else "result: ") + " ".join(m["content"].split())[:160]
        for m in middle
    ]
    note = (
        f"{messages[0]['content']}\n\nEARLIER STEPS OF THIS TASK, shortened to fit. Your "
        "instructions, the rules and the open promises above are unchanged.\n" + "\n".join(lines)
    )
    return [{"role": "user", "content": note}, *tail], len(middle)


class Executor:
    def __init__(
        self,
        *,
        sessions: async_sessionmaker[AsyncSession],
        registries: Registries,
        router: Router,
        mode: Mode,
        checkpointer: BaseCheckpointSaver[Any],
        review: Review | None = None,
    ) -> None:
        self._sessions = sessions
        self._registries = registries
        self._router = router
        self._mode = mode
        self._tools = build_tools(review)
        self._graph = self._build().compile(checkpointer=checkpointer)

    def _build(self) -> StateGraph[State]:
        graph: StateGraph[State] = StateGraph(State)
        graph.add_node("assemble", self._assemble)
        graph.add_node("think", self._think)
        graph.add_node("act", self._act)
        graph.add_node("finish", self._finish)
        graph.add_edge(START, "assemble")
        graph.add_edge("assemble", "think")
        graph.add_edge("think", "act")
        graph.add_conditional_edges(
            "act", lambda state: "finish" if state.get("done") else "think", ["finish", "think"]
        )
        graph.add_edge("finish", END)
        return graph

    async def run(self, task_id: Any, *, attempt: int = 1) -> Outcome:
        """Run a task's agent to the end, or continue where a stopped run left off."""
        config = {"configurable": {"thread_id": f"task:{task_id}"}, "recursion_limit": 100}
        saved = await self._graph.aget_state(config)
        # Something is saved and unfinished: go on from there. Otherwise start.
        start: State | None = None if saved.next else {"task_id": str(task_id)}
        state = await self._graph.ainvoke(start, config)
        return Outcome(
            summary=state.get("summary", ""),
            turns=state.get("turn", 0),
            tools_used=tuple(state.get("tools_used", [])),
            stopped_because=state.get("stopped_because", "done"),
        )

    # --- the nodes -----------------------------------------------------------------

    def _granted(self, env: Env) -> list[Tool]:
        return [self._tools[grant.name] for grant in env.agent.tools if grant.name in self._tools]

    async def _env(self, db: AsyncSession, state: State) -> Env:
        task = await db.get(Task, uuid.UUID(state["task_id"]))
        if task is None:
            raise LookupError("the task no longer exists")
        return await build_env(db, self._registries, self._mode, task, turn=state.get("turn", 0))

    async def _assemble(self, state: State) -> State:
        async with unit_of_work(self._sessions) as db:
            env = await self._env(db, state)
            assembled = await assemble(env)
            kinds = plannable_kinds(self._registries)
            how = protocol.instructions(self._granted(env), env.agent.model.max_turns, kinds)
            self._trace(
                db,
                env,
                "context",
                context=[part.for_record() for part in assembled.parts],
                action={"tokens": assembled.tokens},
                reason=f"Context built from the {env.agent.id} entry, version {env.agent.version}.",
            )
            return {
                "system": f"{assembled.text}\n\n{how}",
                "messages": [{"role": "user", "content": "Begin. Answer with one JSON object."}],
                "turn": 0,
                "done": False,
                "tools_used": [],
            }

    async def _think(self, state: State) -> State:
        async with unit_of_work(self._sessions) as db:
            env = await self._env(db, state)
            await self._check_budget(db, env)
        # The steps of this task so far are kept within half of the agent's
        # context. What is above them (rules, product entry, open promises) is
        # the system text and is never shortened here.
        messages, folded = compact_steps(state["messages"], env.agent.model.max_context_tokens // 2)
        if folded:
            async with unit_of_work(self._sessions) as db:
                env = await self._env(db, state)
                self._trace(
                    db,
                    env,
                    "compaction",
                    action={"steps_folded": folded, "kept_whole": len(messages) - 1},
                    reason="Earlier steps of the task shortened to fit; the last two are whole.",
                )
        call = ModelCall(
            route=env.agent.model.route,
            system=state["system"],
            messages=tuple(Message(m["role"], m["content"]) for m in messages),
            max_tokens=env.agent.model.max_tokens_per_step,
        )
        reply = await self._router.complete(call)
        async with unit_of_work(self._sessions) as db:
            env = await self._env(db, state)
            self._trace(
                db,
                env,
                "model",
                model=f"{reply.provider}:{reply.model}",
                tokens_in=reply.tokens_in,
                tokens_out=reply.tokens_out,
                cost_usd=reply.cost_usd,
                action={"turn": state.get("turn", 0) + 1},
                reason="One step of the agent's thinking.",
            )
        return {
            "messages": [*messages, {"role": "assistant", "content": reply.text}],
            "turn": state.get("turn", 0) + 1,
        }

    async def _act(self, state: State) -> State:
        step = protocol.parse(state["messages"][-1]["content"])
        turn = state.get("turn", 0)
        used = list(state.get("tools_used", []))
        async with unit_of_work(self._sessions) as db:
            env = await self._env(db, state)
            last_turn = turn >= env.agent.model.max_turns
            if step.done:
                return {"done": True, "summary": step.summary, "stopped_because": "done"}
            result = step.problem or await self._run_tool(db, env, step, used)
        if last_turn:
            return {
                "done": True,
                "tools_used": used,
                "summary": "Stopped: the agent used all its turns.",
                "stopped_because": "turns",
            }
        left = env.agent.model.max_turns - turn
        shown = result if isinstance(result, str) else json.dumps(result, default=str)
        note = f"RESULT: {shown[:MAX_RESULT_CHARS]}\n({left} turns left. One JSON object.)"
        return {
            "messages": [*state["messages"], {"role": "user", "content": note}],
            "tools_used": used,
        }

    async def _run_tool(
        self, db: AsyncSession, env: Env, step: protocol.Step, used: list[str]
    ) -> dict[str, Any] | str:
        granted = {tool.name.value: tool for tool in self._granted(env)}
        tool = granted.get(step.tool or "")
        if tool is None:
            # Not in this agent's entry, so for this agent it does not exist.
            self._trace(
                db, env, "tool", action={"tool": step.tool, "ok": False}, reason="Tool not granted."
            )
            return f"You have no tool called {step.tool!r}. Yours: {', '.join(sorted(granted))}."
        try:
            args = tool.args.model_validate(step.args)
        except ValidationError as error:
            problems = "; ".join(
                f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors()[:5]
            )
            self._trace(
                db,
                env,
                "tool",
                action={"tool": tool.name.value, "ok": False, "args": _short(step.args)},
                reason=f"Bad arguments. {problems}"[:500],
            )
            return f"The arguments are not valid. {problems}"
        try:
            async with db.begin_nested():  # a failed tool leaves nothing half-written
                result = await tool.run(env, args)
            ok, reason = True, step.thought
        except ToolError as error:
            result, ok, reason = {"error": str(error)}, False, str(error)
        used.append(tool.name.value)
        self._trace(
            db,
            env,
            "tool",
            # The arguments are the agent's own words, kept so a trace shows what was asked.
            action={"tool": tool.name.value, "ok": ok, "args": _short(step.args)},
            reason=reason,
        )
        return result

    async def _finish(self, state: State) -> State:
        async with unit_of_work(self._sessions) as db:
            env = await self._env(db, state)
            self._trace(
                db,
                env,
                "finish",
                action={
                    "turns": state.get("turn", 0),
                    "tools": state.get("tools_used", []),
                    "stopped_because": state.get("stopped_because", "done"),
                },
                reason=state.get("summary", "")[:1_000],
            )
        return {}

    # --- budget and record ---------------------------------------------------------

    async def _check_budget(self, db: AsyncSession, env: Env) -> None:
        day_start = env.now.replace(hour=0, minute=0, second=0, microsecond=0)
        spent = await db.scalar(
            select(func.coalesce(func.sum(TraceStep.cost_usd), 0)).where(
                TraceStep.owner_id == env.owner_id,
                TraceStep.agent == env.agent.id,
                TraceStep.step == "model",
                TraceStep.virtual_at >= day_start,
                # A run's days are its own: another run can share the same dates.
                *((TraceStep.run_id == env.run_id,) if env.run_id else ()),
            )
        )
        limit = env.agent.model.max_cost_usd_per_day
        if Decimal(spent or 0) >= limit:
            raise OverBudget(f"{env.agent.id} has spent its ${limit} for the day")

    def _trace(self, db: AsyncSession, env: Env, step: str, **fields: Any) -> None:
        db.add(
            TraceStep(
                owner_id=env.owner_id,
                run_id=env.run_id,
                task_id=env.task.id,
                step=step,
                trigger=env.task.trigger,
                agent=env.agent.id,
                agent_version=str(env.agent.version),
                mode=self._mode,
                virtual_at=env.now,
                **{"action": {}, "reason": "", **fields},
            )
        )


__all__ = ["Executor", "ModelUnavailable", "Outcome", "OverBudget"]


def _short(value: Any, limit: int = 600) -> Any:
    """A tool's arguments for a trace: long text is cut, the shape is kept."""
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + "…"
    if isinstance(value, dict):
        return {str(k): _short(v, limit) for k, v in list(value.items())[:20]}
    if isinstance(value, list):
        return [_short(v, limit) for v in value[:20]]
    return value

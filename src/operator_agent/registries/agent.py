"""The agent registry: every agent is a record with the same fields.

One shared executor runs any record. A new specialist is a new record, not new code.
"""

from __future__ import annotations

from decimal import Decimal
from string import Formatter
from typing import Self

from pydantic import Field, model_validator

from operator_agent.domain.enums import (
    ContextSource,
    MemoryScope,
    ModelRoute,
    PolicyTier,
    ToolName,
)
from operator_agent.domain.tools import TIER_FLOOR, is_at_least_as_strict
from operator_agent.registries.common import Entry, EntryId, LongText, ShortText, Versioned

# The slots the executor fills in an agent's instructions.
INSTRUCTION_SLOTS = frozenset({"owner_name", "owner_voice", "product_name", "goal"})

# Parts that must never be shortened to make room.
ALWAYS_PROTECTED = frozenset(
    {ContextSource.OWNER_RULES, ContextSource.PRODUCT_ENTRY, ContextSource.OPEN_COMMITMENTS}
)


class ModelBudget(Entry):
    route: ModelRoute
    max_context_tokens: int = Field(ge=500, le=200_000)
    max_tokens_per_step: int = Field(ge=50, le=16_000)
    max_turns: int = Field(ge=1, le=30)
    max_cost_usd_per_day: Decimal = Field(ge=0)


class ToolGrant(Entry):
    name: ToolName
    tier: PolicyTier

    @model_validator(mode="after")
    def _not_looser_than_the_floor(self) -> Self:
        floor = TIER_FLOOR[self.name]
        if not is_at_least_as_strict(self.tier, floor):
            raise ValueError(
                f"tool {self.name.value}: {self.tier.value} is looser than the floor {floor.value}"
            )
        return self


class ContextPart(Entry):
    source: ContextSource
    budget_tokens: int = Field(ge=1, le=100_000)
    protected: bool = False  # never trimmed or summarized


class ContextRecipe(Entry):
    """What enters the agent's context, in order, and what is kept out."""

    parts: tuple[ContextPart, ...] = Field(min_length=2)
    kept_out: tuple[ShortText, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _shape(self) -> Self:
        sources = [part.source for part in self.parts]
        if len(set(sources)) != len(sources):
            raise ValueError("a context source may appear only once")
        if self.parts[0].source is not ContextSource.OWNER_RULES:
            raise ValueError("the owner's rules must be the first part of every context")
        if self.parts[-1].source is not ContextSource.TASK:
            raise ValueError("the task must be the last part of every context")
        for part in self.parts:
            if part.source in ALWAYS_PROTECTED and not part.protected:
                raise ValueError(f"{part.source.value} must be marked protected")
        return self

    @property
    def total_budget(self) -> int:
        return sum(part.budget_tokens for part in self.parts)


class MemoryAccess(Entry):
    reads: tuple[MemoryScope, ...] = ()
    writes: tuple[MemoryScope, ...] = ()


class Agent(Versioned):
    base: EntryId | None = None  # the record this one inherits from
    abstract: bool = False  # a base that is never run itself
    role: ShortText
    goal: ShortText
    instructions: LongText
    model: ModelBudget
    tools: tuple[ToolGrant, ...] = Field(min_length=1)
    context: ContextRecipe
    memory: MemoryAccess
    triggers: tuple[ShortText, ...] = Field(min_length=1)
    skills: tuple[EntryId, ...] = ()
    evals: tuple[EntryId, ...] = ()

    @model_validator(mode="after")
    def _instructions_use_known_slots(self) -> Self:
        used = {name for _, name, _, _ in Formatter().parse(self.instructions) if name}
        unknown = sorted(used - INSTRUCTION_SLOTS)
        if unknown:
            raise ValueError(f"instructions use unknown slots: {', '.join(unknown)}")
        return self

    @model_validator(mode="after")
    def _tools_are_consistent(self) -> Self:
        names = [grant.name for grant in self.tools]
        if len(set(names)) != len(names):
            raise ValueError("a tool may be granted only once")
        can_write = ToolName.WRITE_MEMORY in names
        if can_write != bool(self.memory.writes):
            raise ValueError("memory.writes and the write_memory tool must be granted together")
        if ToolName.READ_MEMORY in names and not self.memory.reads:
            raise ValueError("the read_memory tool needs at least one scope in memory.reads")
        return self

    @model_validator(mode="after")
    def _context_fits_the_model(self) -> Self:
        if self.context.total_budget > self.model.max_context_tokens:
            raise ValueError(
                f"context parts add up to {self.context.total_budget} tokens, more than "
                f"model.max_context_tokens ({self.model.max_context_tokens})"
            )
        return self

    def tier_of(self, tool: ToolName) -> PolicyTier | None:
        for grant in self.tools:
            if grant.name is tool:
                return grant.tier
        return None

    def has_tool(self, tool: ToolName) -> bool:
        return self.tier_of(tool) is not None

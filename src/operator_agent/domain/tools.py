"""Limits on tools that hold whatever a registry entry says.

A registry entry may make a tool *stricter* than its floor, never looser. So a
rule such as "a pilot order waits for the owner" cannot be removed by editing
an agent's or an owner's entry.
"""

from __future__ import annotations

from operator_agent.domain.enums import PolicyTier, ToolName

_STRICTNESS = {
    PolicyTier.ACT: 0,
    PolicyTier.ACT_AND_TELL: 1,
    PolicyTier.WAIT_FOR_OWNER: 2,
    PolicyTier.NEVER: 3,
}

# The loosest tier each tool may run under.
TIER_FLOOR: dict[ToolName, PolicyTier] = {
    ToolName.READ_PIPELINE: PolicyTier.ACT,
    ToolName.READ_MEMORY: PolicyTier.ACT,
    ToolName.READ_PRODUCT: PolicyTier.ACT,
    ToolName.READ_SOURCE: PolicyTier.ACT,
    ToolName.READ_ORDER_STATUS: PolicyTier.ACT,
    ToolName.WRITE_MEMORY: PolicyTier.ACT,
    ToolName.WRITE_PLAN: PolicyTier.ACT,
    ToolName.WRITE_FORECAST: PolicyTier.ACT,
    ToolName.CREATE_TASK: PolicyTier.ACT,
    ToolName.CREATE_TASKS: PolicyTier.ACT,
    ToolName.HAND_TO_OWNER: PolicyTier.ACT,
    ToolName.READ_FILE: PolicyTier.ACT,
    ToolName.WRITE_FILE: PolicyTier.ACT,
    ToolName.LIST_FILES: PolicyTier.ACT,
    ToolName.REQUEST_APPROVAL: PolicyTier.ACT,
    ToolName.ASK_OWNER: PolicyTier.ACT,
    ToolName.PROPOSE_MAIL: PolicyTier.ACT_AND_TELL,
    ToolName.PROPOSE_CALL: PolicyTier.ACT_AND_TELL,
    ToolName.PROPOSE_ORDER: PolicyTier.WAIT_FOR_OWNER,
}

# Tools that can lead to something leaving the system.
OUTWARD_TOOLS: frozenset[ToolName] = frozenset(
    {
        ToolName.PROPOSE_MAIL,
        ToolName.PROPOSE_CALL,
        ToolName.PROPOSE_ORDER,
        ToolName.REQUEST_APPROVAL,
        ToolName.ASK_OWNER,
    }
)


def is_at_least_as_strict(tier: PolicyTier, floor: PolicyTier) -> bool:
    return _STRICTNESS[tier] >= _STRICTNESS[floor]


def stricter_of(first: PolicyTier, second: PolicyTier) -> PolicyTier:
    return first if _STRICTNESS[first] >= _STRICTNESS[second] else second

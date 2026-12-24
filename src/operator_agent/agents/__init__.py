"""The agents: one executor that runs any registry entry.

context     what an agent is shown, built from its entry's recipe
tools       what an agent can ask for; every one is plain code
protocol    how an agent asks: one JSON step per turn
executor    the loop: assemble, think, act, repeat, finish (LangGraph)
runner      the task queue
planning    when the lead agent is woken
reader      the model that turns a reply into a form (no tools)
reviewer    the model that reads a draft before it is proposed
"""

from operator_agent.agents.executor import Executor, Outcome, OverBudget
from operator_agent.agents.planning import wake_the_planner
from operator_agent.agents.reader import ModelReader
from operator_agent.agents.reviewer import build_reviewer
from operator_agent.agents.runner import TaskReport, TaskRunner

__all__ = [
    "Executor",
    "ModelReader",
    "Outcome",
    "OverBudget",
    "TaskReport",
    "TaskRunner",
    "build_reviewer",
    "wake_the_planner",
]

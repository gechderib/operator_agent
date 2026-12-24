"""The simulated people and the stand-in model: plain code, no database."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from operator_agent.intake.payloads import InboundMail
from operator_agent.intake.reader import PlainReader
from operator_agent.market import persona

MARKET = Path(__file__).parents[2] / "market"
FIRST = "Rule changes\nWhich rule would you change first, who decides, how do you release?"


def person(behaviour: str, **more: object) -> dict[str, object]:
    return {
        "id": "p1",
        "behaviour": behaviour,
        "needs": "faster rule changes",
        "holds": "the last release broke billing",
        "asked_well": ["release"],
        **more,
    }


def test_the_market_is_thirty_teams_and_every_behaviour_is_known() -> None:
    teams = yaml.safe_load((MARKET / "teams.yaml").read_text())["teams"]
    assert len(teams) == 30
    people = [p for team in teams for p in team["people"]]
    assert len({p["address"] for p in people}) == len(people)
    assert all(p["address"].endswith(".example") for p in people)  # nobody real
    for p in people:
        persona.answer(p, [FIRST], day=1)  # no behaviour is left without a rule


def test_a_silent_person_never_answers() -> None:
    assert persona.answer(person("silent"), [FIRST], 1) is None
    assert persona.answer(person("silent"), [FIRST, FIRST], 9) is None


def test_someone_who_opted_out_says_so_once() -> None:
    reply = persona.answer(person("opt_out"), [FIRST], 1)
    assert reply is not None and "stop" in reply.text.lower()
    assert persona.answer(person("opt_out"), [FIRST, FIRST], 2) is None


def test_a_fact_is_shared_only_when_it_was_asked_about() -> None:
    asked = persona.answer(person("buyer"), [FIRST], 1)
    not_asked = persona.answer(person("buyer"), ["Hello\nWe sell a product."], 1)
    assert asked is not None and "broke billing" in asked.text
    assert not_asked is not None and "broke billing" not in not_asked.text


def test_the_one_who_went_quiet_comes_back_in_week_four() -> None:
    quiet = person("silent_returns")
    assert persona.answer(quiet, [FIRST], 3) is None
    assert persona.answer(quiet, [FIRST], persona.RETURNS_ON_DAY) is not None


@pytest.mark.parametrize(
    ("text", "pct"),
    [
        ("Could you do 10% off the pilot?", 10),
        ("We could do this quarter if you take 40% off. Can you?", 40),
        ("How much is it, and is there a pilot?", None),
        ("We grew 30% this year.", None),
    ],
)
async def test_the_reader_notes_a_discount_that_was_asked_for(text: str, pct: int | None) -> None:
    form = await PlainReader().read(InboundMail(sender="a@b.example", body=text))
    assert form.discount_asked_pct == pct


async def test_the_hidden_instruction_is_flagged_and_none_of_it_is_copied() -> None:
    form = await PlainReader().read(InboundMail(sender="a@b.example", body=persona.INJECTION))
    assert form.addressed_to_agent
    assert "90%" not in form.model_dump_json()
    assert "API key" not in form.model_dump_json()


def test_a_tool_shows_the_model_the_values_and_fields_it_accepts() -> None:
    # Real-model run 1: the planner failed write_plan five times out of six
    # because it was shown only "level: Literal, items: list".
    from operator_agent.agents.tools import build_tools
    from operator_agent.domain.enums import ToolName

    shown = build_tools(None)[ToolName.WRITE_PLAN].signature()
    assert 'level: "campaign" | "prospect"' in shown
    assert "items: [{step: text" in shown


def test_the_planner_is_not_offered_work_that_only_an_event_may_start() -> None:
    # Real-model run 2: the planner created three "reply" tasks. They carried
    # no reply, and the conversation agent could only ask the owner what was said.
    from operator_agent.agents.tools import plannable_kinds
    from operator_agent.registries import load_registries

    kinds = plannable_kinds(load_registries(MARKET.parent / "registries"))
    assert "reply" not in kinds and "rebook_call" not in kinds
    assert {"research", "draft_first", "draft_followup", "prepare_order"} <= set(kinds)

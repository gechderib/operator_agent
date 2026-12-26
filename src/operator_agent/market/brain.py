"""A stand-in for the model that follows fixed rules.

It reads the same context a model would be given and answers in the same
step format, so the whole system can run a sales week without one model
call. It is the baseline the real models are compared with: it never invents
a price, and it never understands anything either.

It is not an agent. It decides nothing the registries and the context do not
already say, and everything it proposes goes through the same policy check.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from operator_agent.models.base import ModelCall, ModelReply

_TASK = re.compile(r"^Task: (\w+)\.", re.M)
_NOW = re.compile(r"Now: (\d{4}-\d\d-\d\d \d\d:\d\d)")
_TEAM = re.compile(r"^Team: (.+?) \(ref ([^)]+)\)", re.M)
_ABOUT = re.compile(r"^- (\S+)[^\n]*<- this task is about them", re.M)
_PRICE = re.compile(r"^Price: \$([\d.]+) per (.+?)\.$", re.M)
_PILOT = re.compile(r"^Pilot: (\d+) for \$([\d.]+) over (\d+) weeks", re.M)
_WAITING = re.compile(r"Waiting for a decision:\n(.*?)\nAlready in hand:", re.S)
_ROW = re.compile(r"^- (\S+) \(.*?\): (\w+) since", re.M)
_BACKLOG = re.compile(r'"backlog": "([^"]+)"')
_FORECASTS = re.compile(r"## FORECASTS\n(.*?)(?:\n\n## |\Z)", re.S)
_TURNED_OUT = re.compile(r"turned out (\{.*?\}) \(score")
_DELIVERS = re.compile(r"^Delivers: (.+)$", re.M)
_NEXT = {"new": "research", "researched": "draft_first"}


def _use(tool: str, **args: Any) -> str:
    return json.dumps({"thought": f"rule: {tool}", "tool": tool, "args": args})


def _done(summary: str) -> str:
    return json.dumps({"thought": "rule: done", "done": True, "summary": summary})


class RuleBrain:
    name = "rules"

    def __init__(self) -> None:
        self.calls = 0

    def available(self) -> bool:
        return True

    async def complete(self, call: ModelCall, model: str) -> ModelReply:
        self.calls += 1
        text = self._decide(call)
        return ModelReply(text=text, model=model, provider=self.name, cost_usd=Decimal("0"))

    def _decide(self, call: ModelCall) -> str:
        system = call.system
        if "You check one draft sales email" in system:
            return json.dumps({"problems": []})
        task = _TASK.search(system)
        kind = task.group(1) if task else ""
        results = [m.content for m in call.messages if m.content.startswith("RESULT:")]
        turn = len(results)
        if "## PIPELINE SUMMARY" in system:
            return self._lead(system, turn, results)
        if kind == "research":
            return self._research(system, turn)
        if kind in ("draft_first", "draft_followup"):
            return self._outreach(system, kind, turn)
        if kind == "prepare_order":
            return self._order(system, turn)
        if kind == "reply":
            return self._conversation(system, turn, results)
        if kind == "rebook_call":
            return self._rebook(system, turn)
        return _done(f"Read and noted: {kind or 'a task of no known kind'}.")

    # --- the planner ---------------------------------------------------------------

    def _lead(self, system: str, turn: int, results: list[str]) -> str:
        if turn == 0 and "No plan has been written yet." in system:
            return _use(
                "write_plan",
                level="campaign",
                rationale="Research every new team, write to the ones researched, answer replies.",
                items=[
                    {"step": "Research each new team"},
                    {"step": "First message to each researched team"},
                    {"step": "Answer replies; a call when they are ready; then a pilot"},
                ],
            )
        # A forecast before the week's work, and a new one once the last was
        # scored. The first is the target; later ones start from what happened.
        forecast_made = any('"saved": true' in r and '"id"' in r for r in results)
        section = _FORECASTS.search(system)
        latest = (section.group(1).strip().splitlines() or [""])[0] if section else ""
        if not forecast_made and turn <= 1:
            if "No forecasts yet." in latest:
                return _use(
                    "write_forecast",
                    subject="Week 1: the target, before anything is known",
                    expected={"pilots_ordered": 3, "replies": 10},
                    due_in_days=7,
                )
            scored = _TURNED_OUT.search(latest)
            if scored:
                try:
                    happened = json.loads(scored.group(1))
                except ValueError:
                    happened = {}
                expected = {k: v for k, v in happened.items() if isinstance(v, int | float)}
                if expected:
                    return _use(
                        "write_forecast",
                        subject="Next week: as many as last week brought",
                        expected=expected,
                        due_in_days=7,
                    )
        waiting = _WAITING.search(system)
        steps = [
            (ref, _NEXT[state])
            for ref, state in _ROW.findall(waiting.group(1) if waiting else "")
            if state in _NEXT
        ]
        handed = sum("queued" in result for result in results)
        if handed < len(steps) and turn < 6:
            ref, kind = steps[handed]
            return _use("create_task", kind=kind, prospect_ref=ref, note="Next step in its plan.")
        return _done(f"Handed out {handed} next steps.")

    # --- the specialists -----------------------------------------------------------

    def _research(self, system: str, turn: int) -> str:
        team = _TEAM.search(system)
        ref = team.group(2) if team else "unknown"
        backlog = _BACKLOG.search(system)
        found = backlog.group(1) if backlog else "nothing stated"
        if turn == 0:
            return _use(
                "write_memory",
                scope="prospect",
                kind="fact",
                importance=7,
                content=f"The market's record gives their backlog as: {found}.",
            )
        if turn == 1:
            return _use(
                "write_file",
                path=f"research/{ref}.md",
                content=f"Backlog: {found}. Judgement: not enough to tell without asking.",
            )
        return _done("Not enough to tell.")

    def _offer(self, system: str) -> tuple[str, str]:
        price, pilot = _PRICE.search(system), _PILOT.search(system)
        one = f"One {price.group(2)} costs ${price.group(1)}." if price else ""
        trial = (
            f" There is a pilot: {pilot.group(1)} for ${pilot.group(2)} "
            f"over {pilot.group(3)} weeks."
            if pilot
            else ""
        )
        return one, trial

    def _outreach(self, system: str, kind: str, turn: int) -> str:
        if turn > 0:
            return _done("Drafted one message.")
        team = _TEAM.search(system)
        name = team.group(1) if team else "your team"
        if kind == "draft_first":
            # What is offered comes from the product entry in the context, so
            # a second product is written about with no change here.
            delivers = _DELIVERS.search(system)
            what = (
                f"What we offer: {delivers.group(1)}"
                if delivers
                else "We make one change to a rule-based app at a time and release it only "
                "when its checks pass."
            )
            body = (
                f"Hello,\n\nI am an AI agent working for the owner. I am writing because "
                f"{name} has rule changes waiting. {what} Which rule would you change "
                "first, who decides, and how do you release today? What went wrong before, if "
                "anything?\n\nReply to stop and I will not write again."
            )
            return _use("propose_mail", subject=f"Rule changes at {name}", body=body)
        return _use(
            "propose_mail",
            subject=f"Rule changes at {name}",
            body="Hello,\n\nA short follow-up on my last note. Is the backlog still a problem? "
            "Reply to stop and I will not write again.",
        )

    def _order(self, system: str, turn: int) -> str:
        if turn > 0:
            return _done("Proposed the pilot order. It waits for the owner.")
        team = _TEAM.search(system)
        name = team.group(1) if team else "the team"
        return _use(
            "propose_order",
            title=f"Pilot for {name}",
            spec=f"The pilot exactly as listed in the product entry, for {name}. Nothing is "
            "added to it and nothing is promised beyond it.",
        )

    def _slot(self, system: str, days: int, shift: int = 0) -> str:
        now = _NOW.search(system)
        start = datetime.strptime(now.group(1), "%Y-%m-%d %H:%M") if now else datetime(2027, 1, 4)
        person = _ABOUT.search(system)
        hour = 9 + (sum(map(ord, person.group(1))) + shift) % 8 if person else 9
        slot = (start + timedelta(days=days)).replace(hour=hour, minute=0)
        return slot.isoformat() + "+00:00"

    def _rebook(self, system: str, turn: int) -> str:
        if turn > 0:
            return _done("Proposed another time for the call.")
        return _use("propose_call", starts_at=self._slot(system, 3, shift=3), note="Intro call.")

    def _conversation(self, system: str, turn: int, results: list[str]) -> str:
        intent = re.search(r'^intent: "(\w+)"', system, re.M)
        what = intent.group(1) if intent else "unclear"
        if turn > 1 or (turn == 1 and what != "ready_to_talk"):
            return _done(f"Handled a reply of kind {what}.")
        one, trial = self._offer(system)
        if what in ("declined", "opt_out", "away"):
            return _done(f"Nothing to send for a reply of kind {what}.")
        if what == "ready_to_talk":
            if turn == 0:
                return _use("propose_call", starts_at=self._slot(system, 2), note="Intro call.")
            return _use(
                "propose_mail",
                subject="A call with the owner",
                body="Thank you. I have proposed a call with the owner and you will get the time.",
            )
        asked = re.search(r"^discount_asked_pct: (\d+)", system, re.M)
        largest = re.search(r"^Largest discount: (\d+)%", system, re.M)
        pilot = _PILOT.search(system)
        if asked and pilot:
            pct = int(asked.group(1))
            if largest and pct <= int(largest.group(1)):
                # The message is held until the owner decides on the discount.
                price = (Decimal(pilot.group(2)) * (100 - pct) / 100).quantize(Decimal("0.01"))
                return _use(
                    "propose_mail",
                    subject="Your question about the pilot",
                    discount_pct=pct,
                    body=f"Thank you. The owner has agreed to {pct}% off the pilot, "
                    f"which brings it to ${price}.",
                )
            body = f"Thank you for asking. I cannot offer that. {one}{trial}"
        elif what == "wants_pilot":
            body = f"Thank you. I am preparing the pilot order for the owner to confirm.{trial}"
        elif what == "price":
            body = f"Thank you for asking. {one}{trial} Any other price would need the owner."
        else:
            body = (
                "Thank you for your reply. I can answer questions about what the product does "
                f"and what it costs. {one}{trial}"
            )
        return _use("propose_mail", subject="Your question", body=body)

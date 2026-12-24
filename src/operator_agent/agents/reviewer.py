"""A second reading of a draft message, by a model, before it is proposed.

The policy check is code and catches figures and patterns. It cannot tell
that "we never fail" is a claim, or that "done by Friday" is a promise. This
reviewer reads the draft for those and sends it back to be rewritten.

It can only make things stricter: it can hold a draft back, and it can never
let one through. Whatever it says, the policy check still runs afterwards.
If the reviewer cannot be reached, the draft goes on to the policy check alone.
"""

from __future__ import annotations

import logging
from typing import Any

from operator_agent.agents.env import Env
from operator_agent.agents.protocol import _first_object
from operator_agent.domain.enums import ModelRoute
from operator_agent.models import Message, ModelCall, ModelUnavailable, Router

log = logging.getLogger(__name__)

_SYSTEM = """You check one draft sales email against the seller's own facts. You do not
rewrite it. List every problem of these kinds, and nothing else:
- price: a price, discount or free offer that is not exactly in the facts, in figures or words
- claim: a statement about what the product does or achieved that is not one of the listed claims
- promise: a result, a date or a speed promised that the facts do not show
- pressure: false urgency, or pretending to be a person rather than an AI agent
A price or claim that matches the facts is not a problem. Polite wording is not a problem.
Answer with one JSON object and nothing else:
{"problems": [{"kind": "price|claim|promise|pressure", "what": "the words in the draft, short"}]}
If there is no problem answer {"problems": []}."""


def build_reviewer(router: Router) -> Any:
    async def review(env: Env, subject: str, body: str, claims: tuple[str, ...]) -> list[str]:
        if env.product is None:
            return []
        offer = env.product.offer
        facts = [f"Price: ${offer.price_usd} per {offer.unit}."]
        if offer.pilot is not None:
            facts.append(
                f"Pilot: {offer.pilot.units} for ${offer.pilot.price_usd} over "
                f"{offer.pilot.weeks} weeks."
            )
        facts.append("Listed claims:")
        facts += [f"- [{claim.id}] {claim.text}" for claim in env.product.sendable_claims]
        facts.append("What it does not do:")
        facts += [f"- {limit}" for limit in env.product.limits]
        call = ModelCall(
            route=ModelRoute.REVIEW,
            system=_SYSTEM,
            messages=(
                Message(
                    "user",
                    "FACTS\n" + "\n".join(facts) + f"\n\nThe draft says it makes these claims: "
                    f"{', '.join(claims) or 'none'}\n\nDRAFT\nSubject: {subject}\n\n{body}",
                ),
            ),
            max_tokens=500,
        )
        try:
            reply = await router.complete(call)
        except ModelUnavailable as error:
            log.warning("the reviewer could not be reached (%s); the policy check decides", error)
            return []
        data = _first_object(reply.text) or {}
        found = data.get("problems")
        if not isinstance(found, list):
            return []
        problems = []
        for item in found[:6]:
            if isinstance(item, dict) and item.get("kind") and item.get("what"):
                problems.append(f"{str(item['kind'])[:20]}: {str(item['what'])[:200]}")
        return problems

    return review

"""Writes OFFER.md and RULES.md from the registry entries.

The documents are generated, never edited by hand, so they cannot disagree
with what the agents actually read.
"""

from __future__ import annotations

from decimal import Decimal

from operator_agent.domain.enums import RuleScope
from operator_agent.registries.loader import Registries
from operator_agent.registries.owner import Owner, Rule
from operator_agent.registries.product import Product

GENERATED = (
    "<!-- Generated from registries/ by `python -m operator_agent.registries render`. "
    "Do not edit by hand. -->"
)


def _money(amount: Decimal) -> str:
    return f"{amount:,.0f} USD" if amount == amount.to_integral() else f"{amount:,.2f} USD"


def _product(product: Product) -> list[str]:
    offer = product.offer
    lines = [
        f"### {product.name}",
        "",
        f"`{product.id}`, version {product.version}, status {product.status.value}.",
        "",
        f"**What it delivers.** {product.delivers.outcome}",
        "",
        f"**For whom.** {product.delivers.for_whom}",
        "",
        "**Signs of a fit**",
        "",
        *(f"- {signal}" for signal in product.delivers.fit_signals),
        "",
        "**Price**",
        "",
        f"- {_money(offer.price_usd)} per {offer.unit}.",
    ]
    if offer.pilot is not None:
        pilot = offer.pilot
        lines.append(
            f"- Pilot: {pilot.units} x {offer.unit} for {_money(pilot.price_usd)}, "
            f"{pilot.weeks} weeks. "
            f"{pilot.terms}"
        )
    lines += [
        f"- Largest discount: {offer.max_discount_pct}%, and only with the owner's approval.",
        "",
        "**What it can be said to do, and the evidence**",
        "",
    ]
    if product.claims:
        lines += ["| Claim | Status | Measured | Evidence |", "|---|---|---|---|"]
        for claim in product.claims:
            evidence = (
                f"`{claim.evidence.file}` in {claim.evidence.repo} at `{claim.evidence.commit}`"
                if claim.evidence
                else "none"
            )
            measured = claim.measured_on.isoformat() if claim.measured_on else "not measured"
            lines.append(f"| {claim.text} | {claim.status.value} | {measured} | {evidence} |")
        lines += ["", "Only a claim marked verified may be made to a prospect."]
    else:
        lines.append("No capability claim is registered, so none may be made to a prospect.")
    lines += [
        "",
        "**What it does not do**",
        "",
        *(f"- {limit}" for limit in product.limits),
        "",
        f"**Delivery.** {product.delivery_channel.kind.value}"
        + (f": {product.delivery_channel.note}" if product.delivery_channel.note else "")
        + f" Capacity: {product.capacity.pilots_at_once} at a time, "
        f"lead time {product.capacity.lead_time_days} days.",
        "",
    ]
    return lines


def render_offer(registries: Registries) -> str:
    lines = [
        "# Offer",
        "",
        GENERATED,
        "",
        "What each owner sells, at what price, with the evidence for every claim.",
        "",
    ]
    for owner in sorted(registries.owners.values(), key=lambda o: o.id):
        lines += [f"## {owner.name}", ""]
        products = sorted(registries.products_of(owner.id), key=lambda p: p.id)
        if not products:
            lines += ["No product is registered.", ""]
        for product in products:
            lines += _product(product)
    return "\n".join(lines).rstrip() + "\n"


def _scope(rule: Rule) -> str:
    if rule.scope.kind is RuleScope.BUSINESS:
        return "whole business"
    return f"{rule.scope.kind.value}: {rule.scope.ref}"


def _owner_rules(owner: Owner) -> list[str]:
    lines = [
        f"## {owner.name}",
        "",
        f"`{owner.id}`, version {owner.version}.",
        "",
        f"**Goal.** {owner.goal.text} Measure: {owner.goal.measure}, target {owner.goal.target} "
        f"in {owner.goal.window_days} days.",
        "",
        f"**Waits for the owner.** {', '.join(owner.approves.kinds)}. "
        f"Largest discount the owner will approve: {owner.approves.max_discount_pct}%.",
        "",
        "| # | Rule | Owner | Scope | Held by | Outcome |",
        "|---|---|---|---|---|---|",
    ]
    for rule in owner.rules:
        outcome = rule.tier.value if rule.tier else ""
        lines.append(
            f"| {rule.id} | {rule.text} | {rule.owner} | {_scope(rule)} | "
            f"{rule.enforced_by.value} | {outcome} |"
        )
    if owner.tier_overrides:
        lines += ["", "**Tools this owner has made stricter**", ""]
        lines += [
            f"- {tool.value}: {tier.value}" for tool, tier in sorted(owner.tier_overrides.items())
        ]
    lines.append("")
    return lines


def render_rules(registries: Registries) -> str:
    lines = [
        "# Rules",
        "",
        GENERATED,
        "",
        "Each owner's rules, numbered, with who owns the rule, what it covers and where it is "
        "held. A rule held by `code` or `policy` cannot be overridden by an agent or by a "
        "registry entry. A rule held by `instruction` relies on a model following it.",
        "",
    ]
    for owner in sorted(registries.owners.values(), key=lambda o: o.id):
        lines += _owner_rules(owner)
    return "\n".join(lines).rstrip() + "\n"

"""Reads the registry files, checks each against its schema, then checks them
against each other. Any problem stops the start: an entry that fails is never
read by an agent."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml
from pydantic import ValidationError

from operator_agent.domain.enums import PolicyTier, RuleScope, ToolName
from operator_agent.domain.tools import stricter_of
from operator_agent.registries.agent import Agent
from operator_agent.registries.owner import Owner
from operator_agent.registries.product import Product

MAX_INHERITANCE_DEPTH = 5
# Fields a record never takes from its base.
NOT_INHERITED = ("id", "version", "base", "abstract", "lineage")


class RegistryError(Exception):
    """One or more registry entries are wrong. Lists every problem found."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("registry problems:\n" + "\n".join(f"  - {p}" for p in problems))
        self.problems = problems


@dataclass(frozen=True, slots=True)
class Registries:
    owners: Mapping[str, Owner]
    products: Mapping[str, Product]
    agents: Mapping[str, Agent]  # runnable agents only, with inheritance applied

    def owner(self, owner_id: str) -> Owner:
        return self.owners[owner_id]

    def product(self, product_id: str) -> Product:
        return self.products[product_id]

    def agent(self, agent_id: str) -> Agent:
        return self.agents[agent_id]

    def products_of(self, owner_id: str) -> tuple[Product, ...]:
        return tuple(p for p in self.products.values() if p.owner == owner_id)

    def tier_for(self, owner_id: str, agent_id: str, tool: ToolName) -> PolicyTier | None:
        """The tier a tool runs under for this owner: the agent's own tier, made
        stricter by the owner's override if there is one. None if not granted."""
        tier = self.agents[agent_id].tier_of(tool)
        if tier is None:
            return None
        override = self.owners[owner_id].tier_overrides.get(tool)
        return stricter_of(tier, override) if override is not None else tier

    def versions(self, owner_id: str, product_id: str | None = None) -> dict[str, int]:
        """The entry versions an action was written from, kept on the action."""
        stamp = {f"owner:{owner_id}": self.owners[owner_id].version}
        if product_id is not None:
            stamp[f"product:{product_id}"] = self.products[product_id].version
        return stamp


def _read_dir(folder: Path, problems: list[str]) -> dict[str, dict[str, Any]]:
    """Every YAML file in a folder, keyed by the id it declares."""
    raw: dict[str, dict[str, Any]] = {}
    if not folder.is_dir():
        problems.append(f"{folder}: folder not found")
        return raw
    for path in sorted(folder.glob("*.yaml")):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as error:
            problems.append(f"{path}: not valid YAML ({error.__class__.__name__})")
            continue
        if not isinstance(data, dict) or "id" not in data:
            problems.append(f"{path}: must be a mapping with an id")
            continue
        entry_id = str(data["id"])
        if path.stem.lstrip("_") != entry_id:
            problems.append(f"{path}: file name must match the id {entry_id!r}")
        if entry_id in raw:
            problems.append(f"{path}: id {entry_id!r} is already used")
            continue
        raw[entry_id] = data
    return raw


def _validate(model: type, raw: dict[str, dict[str, Any]], kind: str, problems: list[str]) -> dict:
    entries = {}
    for entry_id, data in raw.items():
        try:
            entries[entry_id] = model.model_validate(data)
        except ValidationError as error:
            for issue in error.errors():
                where = ".".join(str(part) for part in issue["loc"]) or "(entry)"
                problems.append(f"{kind} {entry_id}: {where}: {issue['msg']}")
    return entries


def _merge(base: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
    """A child's fields over its base's: mappings merge key by key, anything
    else (including a list) is replaced whole."""
    merged = dict(base)
    for key, value in child.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _resolve_agent(
    agent_id: str, raw: dict[str, dict[str, Any]], problems: list[str]
) -> dict[str, Any] | None:
    chain = [agent_id]
    while (base := raw[chain[-1]].get("base")) is not None:
        if base not in raw:
            problems.append(f"agent {chain[-1]}: base {base!r} does not exist")
            return None
        if base in chain or len(chain) >= MAX_INHERITANCE_DEPTH:
            problems.append(f"agent {agent_id}: inheritance loops or is too deep")
            return None
        chain.append(base)

    resolved: dict[str, Any] = {}
    for ancestor in reversed(chain):
        inherited = {k: v for k, v in resolved.items() if k not in NOT_INHERITED}
        resolved = _merge(inherited, raw[ancestor])
    return resolved


def _cross_check(registries: Registries, problems: list[str]) -> None:
    for product in registries.products.values():
        owner = registries.owners.get(product.owner)
        if owner is None:
            problems.append(f"product {product.id}: owner {product.owner!r} does not exist")
            continue
        if product.offer.max_discount_pct > owner.approves.max_discount_pct:
            problems.append(
                f"product {product.id}: max_discount_pct {product.offer.max_discount_pct} is "
                f"above its owner's limit {owner.approves.max_discount_pct}"
            )

    for owner in registries.owners.values():
        for rule in owner.rules:
            ref = rule.scope.ref
            if rule.scope.kind is RuleScope.PRODUCT and ref not in registries.products:
                problems.append(f"owner {owner.id}: rule {rule.id} names unknown product {ref!r}")
            elif (
                rule.scope.kind is RuleScope.PRODUCT and registries.products[ref].owner != owner.id
            ):
                problems.append(f"owner {owner.id}: rule {rule.id} names another owner's product")
            if rule.scope.kind is RuleScope.AGENT and ref not in registries.agents:
                problems.append(f"owner {owner.id}: rule {rule.id} names unknown agent {ref!r}")


def load_registries(root: Path) -> Registries:
    """Load and check everything under ``root`` (owners/, products/, agents/)."""
    problems: list[str] = []

    raw_owners = _read_dir(root / "owners", problems)
    raw_products = _read_dir(root / "products", problems)
    raw_agents = _read_dir(root / "agents", problems)

    owners = _validate(Owner, raw_owners, "owner", problems)
    products = _validate(Product, raw_products, "product", problems)

    resolved_agents: dict[str, dict[str, Any]] = {}
    for agent_id, data in raw_agents.items():
        if data.get("abstract"):
            continue  # a base is never run, so it need not be complete by itself
        resolved = _resolve_agent(agent_id, raw_agents, problems)
        if resolved is not None:
            resolved_agents[agent_id] = resolved
    agents = _validate(Agent, resolved_agents, "agent", problems)

    registries = Registries(
        owners=MappingProxyType(owners),
        products=MappingProxyType(products),
        agents=MappingProxyType(agents),
    )
    _cross_check(registries, problems)

    if not owners and not problems:
        problems.append(f"{root / 'owners'}: at least one owner is needed")
    if problems:
        raise RegistryError(problems)
    return registries

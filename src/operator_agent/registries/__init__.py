"""The three registries that keep the business out of the code: owners,
products and agents. Adding a product, changing a rule or adding a specialist
agent is a change to an entry, checked against its schema."""

from operator_agent.registries.agent import Agent
from operator_agent.registries.loader import Registries, RegistryError, load_registries
from operator_agent.registries.owner import Owner, Rule
from operator_agent.registries.product import Claim, Product

__all__ = [
    "Agent",
    "Claim",
    "Owner",
    "Product",
    "Registries",
    "RegistryError",
    "Rule",
    "load_registries",
]

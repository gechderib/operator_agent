"""Model calls: one interface, several providers, a router that picks."""

from operator_agent.models.base import (
    Message,
    ModelCall,
    ModelClient,
    ModelReply,
    ModelUnavailable,
)
from operator_agent.models.router import Router, build_router
from operator_agent.models.scripted import ScriptedModel

__all__ = [
    "Message",
    "ModelCall",
    "ModelClient",
    "ModelReply",
    "ModelUnavailable",
    "Router",
    "ScriptedModel",
    "build_router",
]

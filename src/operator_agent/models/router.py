"""Chooses who answers a model call.

An agent's registry entry names a *route* (easy, medium, hard, review), never
a model. The settings say which model serves each route at each provider, and
in which order the providers are tried. Changing a model is a change to
``.env``; no agent entry and no code has to change.

With ``OA_MODELS_ENABLED=false`` the router answers nothing, and no agent
runs. That is the default, so nothing is spent until the owner turns it on.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence

from operator_agent.domain.enums import ModelRoute
from operator_agent.models.base import ModelCall, ModelClient, ModelReply, ModelUnavailable
from operator_agent.models.claude_cli import ClaudeCli
from operator_agent.models.openrouter import OpenRouter
from operator_agent.settings import Settings

log = logging.getLogger(__name__)


class Router:
    def __init__(
        self,
        clients: Sequence[ModelClient],
        models: Mapping[str, Mapping[ModelRoute, str]],
        *,
        enabled: bool = True,
    ) -> None:
        self._clients = list(clients)
        self._models = models
        self.enabled = enabled

    @property
    def ready(self) -> bool:
        """Can a call be answered at all, right now?"""
        return self.enabled and any(client.available() for client in self._clients)

    async def complete(self, call: ModelCall) -> ModelReply:
        if not self.enabled:
            raise ModelUnavailable("model calls are turned off (OA_MODELS_ENABLED)")
        problems: list[str] = []
        for client in self._clients:
            model = self._models.get(client.name, {}).get(call.route)
            if not model or not client.available():
                continue
            try:
                return await client.complete(call, model)
            except ModelUnavailable as error:
                # The next provider is tried. Only the reason is kept, never the prompt.
                problems.append(f"{client.name}: {error}")
                log.warning("model call failed at %s: %s", client.name, error)
        raise ModelUnavailable("; ".join(problems) or "no provider serves this route")


def build_router(settings: Settings) -> Router:
    built: dict[str, ModelClient] = {
        ClaudeCli.name: ClaudeCli(
            command=settings.claude_cli,
            timeout_s=settings.model_timeout_s,
            concurrency=settings.model_concurrency,
        ),
        OpenRouter.name: OpenRouter(
            api_key=settings.openrouter_api_key.get_secret_value()
            if settings.openrouter_api_key
            else None,
            base_url=settings.openrouter_base_url,
            timeout_s=settings.model_timeout_s,
        ),
    }
    models: dict[str, dict[ModelRoute, str]] = {
        ClaudeCli.name: {
            ModelRoute.EASY: settings.model_easy,
            ModelRoute.MEDIUM: settings.model_medium,
            ModelRoute.HARD: settings.model_hard,
            ModelRoute.REVIEW: settings.model_review,
        },
        OpenRouter.name: dict.fromkeys(ModelRoute, settings.openrouter_model),
    }
    order = [name for name in settings.model_provider_list if name in built]
    return Router([built[name] for name in order], models, enabled=settings.models_enabled)

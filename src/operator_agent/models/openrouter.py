"""OpenRouter as a model provider. Used when the Claude command is not there
(inside a container, for instance). It needs a key in the settings."""

from __future__ import annotations

from decimal import Decimal

import httpx

from operator_agent.models.base import ModelCall, ModelReply, ModelUnavailable


class OpenRouter:
    name = "openrouter"

    def __init__(
        self,
        *,
        api_key: str | None,
        base_url: str = "https://openrouter.ai/api/v1",
        timeout_s: float = 120,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout_s = timeout_s
        self._transport = transport

    def available(self) -> bool:
        return bool(self._api_key)

    async def complete(self, call: ModelCall, model: str) -> ModelReply:
        if not self._api_key:
            raise ModelUnavailable("no OpenRouter key is set")
        body = {
            "model": model,
            "max_tokens": call.max_tokens,
            "messages": [
                {"role": "system", "content": call.system},
                *({"role": m.role, "content": m.content} for m in call.messages),
            ],
            "usage": {"include": True},
        }
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_s, transport=self._transport
            ) as client:
                response = await client.post(
                    f"{self._base_url}/chat/completions",
                    json=body,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                )
        except httpx.HTTPError as error:
            raise ModelUnavailable(f"OpenRouter: {type(error).__name__}") from error
        if response.status_code != 200:
            raise ModelUnavailable(f"OpenRouter answered {response.status_code}")
        try:
            data = response.json()
            text = str(data["choices"][0]["message"]["content"] or "").strip()
        except (ValueError, KeyError, IndexError, TypeError) as error:
            raise ModelUnavailable("OpenRouter gave no readable answer") from error
        if not text:
            raise ModelUnavailable("OpenRouter gave an empty answer")
        usage = data.get("usage") or {}
        return ModelReply(
            text=text,
            model=model,
            provider=self.name,
            tokens_in=int(usage.get("prompt_tokens") or 0),
            tokens_out=int(usage.get("completion_tokens") or 0),
            cost_usd=Decimal(str(usage.get("cost") or 0)),
        )

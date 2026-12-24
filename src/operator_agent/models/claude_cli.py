"""The Claude Code command-line tool as a model provider.

One call is one run of ``claude -p`` in an empty folder with no tools, no MCP
servers, no settings and no saved session. Only its text answer is used. The
prompt goes in on standard input, so it never appears in a process list.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path

from operator_agent.models.base import ModelCall, ModelReply, ModelUnavailable

_TEXT_ONLY = "\n\nAnswer in text only, complete, with nothing before or after it."


class ClaudeCli:
    name = "claude_cli"

    def __init__(
        self, *, command: str = "claude", timeout_s: float = 120, concurrency: int = 2
    ) -> None:
        self._command = command
        self._timeout_s = timeout_s
        self._slots = asyncio.Semaphore(concurrency)
        self._scratch = Path(tempfile.gettempdir()) / "operator-agent-model"

    def available(self) -> bool:
        return shutil.which(self._command) is not None

    async def complete(self, call: ModelCall, model: str) -> ModelReply:
        if not self.available():
            raise ModelUnavailable("the claude command is not on this machine")
        self._scratch.mkdir(parents=True, exist_ok=True)
        prompt = "\n\n".join(
            message.content if message.role == "user" else f"[YOU ANSWERED]\n{message.content}"
            for message in call.messages
        )
        async with self._slots:
            process = await asyncio.create_subprocess_exec(
                self._command, "-p", "--model", model, "--output-format", "json",
                "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
                "--no-session-persistence", "--setting-sources", "",
                "--system-prompt", call.system + _TEXT_ONLY,
                cwd=str(self._scratch),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )  # fmt: skip
            try:
                out, _ = await asyncio.wait_for(
                    process.communicate(prompt.encode()), self._timeout_s
                )
            except TimeoutError as error:
                process.kill()
                await process.wait()
                raise ModelUnavailable(f"no answer in {self._timeout_s:.0f}s") from error
        return _read(out.decode(errors="replace"), model)


def _read(output: str, model: str) -> ModelReply:
    try:
        data = json.loads(output.strip().splitlines()[-1])
    except (ValueError, IndexError) as error:
        # The output is not quoted: it can hold part of the prompt.
        raise ModelUnavailable("the claude command gave no readable answer") from error
    text = str(data.get("result") or "").strip() if isinstance(data, dict) else ""
    if not isinstance(data, dict) or data.get("is_error") or not text:
        raise ModelUnavailable("the claude command reported an error")
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    tokens_in = sum(
        int(usage.get(name) or 0)
        for name in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )
    try:
        cost = Decimal(str(data.get("total_cost_usd") or 0))
    except InvalidOperation:
        cost = Decimal("0")
    return ModelReply(
        text=text,
        model=model,
        provider=ClaudeCli.name,
        tokens_in=tokens_in,
        tokens_out=int(usage.get("output_tokens") or 0),
        cost_usd=cost,
    )

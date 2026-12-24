"""The five contract tools as an MCP server, for a caller that connects in.

This file is only the wire: names, schemas, and the shape of an MCP answer.
"""

from __future__ import annotations

import json
from typing import Any

import mcp_types as types
from mcp.server.lowlevel import Server

from operator_agent.door.service import NAME, FrontDoor, package_version
from operator_agent.door.tools import TOOLS, run_tool

NO_INPUT: dict[str, Any] = {"type": "object", "properties": {}}


def _result(answer: dict[str, Any], *, is_error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(answer))],
        structured_content=answer,
        is_error=is_error,
    )


async def call_contract_tool(
    door: FrontDoor, name: str, arguments: dict[str, Any] | None
) -> types.CallToolResult:
    outcome = await run_tool(door, name, arguments)
    if outcome.ok:
        return _result(outcome.output or {})
    return _result({"error": outcome.error()}, is_error=True)


def build_mcp_server(door: FrontDoor) -> Server[Any]:
    async def list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=tool.name,
                    description=tool.description,
                    input_schema=tool.takes.model_json_schema() if tool.takes else NO_INPUT,
                    output_schema=tool.returns.model_json_schema(),
                )
                for tool in TOOLS
            ]
        )

    async def call_tool(_ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        return await call_contract_tool(door, params.name, params.arguments)

    return Server(
        NAME,
        version=package_version(),
        instructions="Operator contract v1: describe, start_session, deliver, status, stop.",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )

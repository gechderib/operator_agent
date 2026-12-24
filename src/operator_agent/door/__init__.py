"""The front door: the operator contract's five tools.

``service``     the tools as plain methods; every decision is here
``shapes``      what each tool takes and returns
``mcp_server``  the tools on the wire, as an MCP server
``signing``     the signature check for an HTTPS endpoint
``app``         the web application that serves it
"""

from operator_agent.door.service import FrontDoor

__all__ = ["FrontDoor"]

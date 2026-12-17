"""The backend's client of the MCP server, On-Behalf-Of the user who called the API."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastmcp import Client

from dispute_casework.identity import IdentitySettings, mcp_token

# Ends a whole tool call. The bank client's limit applies to each connect, read, write
# and pool wait, so it bounds no call; a post_action ended here is called again with
# the same action.
CALL_TIMEOUT_SECONDS = 60


@asynccontextmanager
async def mcp_client(
    url: str, user_assertion: str, identity: IdentitySettings, certificate: bytes
) -> AsyncIterator[Client[Any]]:
    """A client whose every call carries one MCP token, exchanged for the user's API
    token when the context opens. The token lives in the client only."""
    token = await mcp_token(user_assertion, identity, certificate)
    async with Client(
        f"{url}/mcp", auth=token, mode="2026-07-28", timeout=CALL_TIMEOUT_SECONDS
    ) as client:
        yield client

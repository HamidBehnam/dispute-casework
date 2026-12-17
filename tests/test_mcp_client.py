"""The backend's client against an MCP server on uvicorn at 127.0.0.1 that verifies
tokens as the real one does, with the On-Behalf-Of credential replaced."""

import asyncio
import socket
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import uvicorn
from azure.core.credentials import AccessToken
from fastmcp import FastMCP
from fastmcp.exceptions import McpError
from starlette.types import Receive, Scope, Send

from dispute_casework import identity as identity_module
from dispute_casework import mcp_client as mcp_client_module
from dispute_casework.identity import IdentitySettings, mcp_token_verifier
from dispute_casework.mcp_client import mcp_client

pytestmark = pytest.mark.block_network(allowed_hosts=["127.0.0.1"])

API_TOKEN = "the-users-api-token"


@pytest.fixture
def exchanges(
    monkeypatch: pytest.MonkeyPatch,
    identity: IdentitySettings,
    claims: Callable[..., dict[str, Any]],
    sign: Callable[[dict[str, Any]], str],
) -> list[str]:
    """The user assertions exchanged; each exchange answers an MCP token."""
    asserted: list[str] = []
    token = sign(claims(identity.mcp_client_id))

    class Exchange:
        def __init__(self, *args: Any, user_assertion: str, **kwargs: Any) -> None:
            asserted.append(user_assertion)

        async def __aenter__(self) -> Exchange:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            pass

        async def get_token(self, *scopes: str) -> AccessToken:
            return AccessToken(token, int(time.time()) + 3600)

    monkeypatch.setattr(identity_module, "OnBehalfOfCredential", Exchange)
    return asserted


@pytest.fixture
def server(
    monkeypatch: pytest.MonkeyPatch, identity: IdentitySettings, jwks_url: str
) -> Iterator[tuple[str, list[bytes]]]:
    """The server's URL and the Authorization header of each request it got."""
    monkeypatch.setattr(identity_module, "jwks_uri", lambda tenant_id: jwks_url)
    mcp = FastMCP("tests", auth=mcp_token_verifier(identity))

    @mcp.tool
    def echo(text: str) -> str:
        return text

    @mcp.tool
    async def silent() -> None:
        await asyncio.sleep(5)

    app = mcp.http_app(stateless_http=True)
    authorizations: list[bytes] = []

    async def recording(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            authorizations.append(dict(scope["headers"]).get(b"authorization", b""))
        await app(scope, receive, send)

    with socket.create_server(("127.0.0.1", 0)) as listener:
        server = uvicorn.Server(uvicorn.Config(recording, log_config=None))
        thread = threading.Thread(target=server.run, args=([listener],))
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started
        try:
            yield f"http://127.0.0.1:{listener.getsockname()[1]}", authorizations
        finally:
            server.should_exit = True
            thread.join(timeout=10)
        assert not thread.is_alive()


def test_one_exchange_serves_three_calls(
    server: tuple[str, list[bytes]], identity: IdentitySettings, exchanges: list[str]
) -> None:
    url, authorizations = server

    async def three_calls() -> list[Any]:
        async with mcp_client(url, API_TOKEN, identity, b"certificate") as client:
            return [
                (await client.call_tool("echo", {"text": text})).data
                for text in ("one", "two", "three")
            ]

    assert asyncio.run(three_calls()) == ["one", "two", "three"]
    assert exchanges == [API_TOKEN]
    assert len(authorizations) >= 3
    assert set(authorizations) == {authorizations[0]}
    assert authorizations[0].startswith(b"Bearer ")


def test_a_silent_server_ends_at_the_timeout(
    server: tuple[str, list[bytes]],
    identity: IdentitySettings,
    exchanges: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url, _ = server
    monkeypatch.setattr(mcp_client_module, "CALL_TIMEOUT_SECONDS", 0.5)

    async def call_silent() -> float:
        async with mcp_client(url, API_TOKEN, identity, b"certificate") as client:
            started = time.monotonic()
            with pytest.raises(McpError) as ended:
                await client.call_tool("silent", {})
            assert ended.value.error.code == -32001
            return time.monotonic() - started

    assert asyncio.run(call_silent()) < 3

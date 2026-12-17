"""The MCP server on uvicorn at 127.0.0.1, asked over HTTP with tokens signed here."""

import asyncio
import socket
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
import uvicorn
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from dispute_casework import identity as identity_module
from dispute_casework.identity import IdentitySettings, issuer
from dispute_casework.mcp_server import create_app

pytestmark = pytest.mark.block_network(allowed_hosts=["127.0.0.1"])

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "tests", "version": "1"},
    },
}


@pytest.fixture
def listener() -> Iterator[socket.socket]:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        yield listener


@pytest.fixture
def base_url(
    listener: socket.socket,
    monkeypatch: pytest.MonkeyPatch,
    identity: IdentitySettings,
    jwks_url: str,
) -> str:
    base_url = f"http://127.0.0.1:{listener.getsockname()[1]}"
    monkeypatch.setenv("IDENTITY_TENANT_ID", identity.identity_tenant_id)
    monkeypatch.setenv("API_CLIENT_ID", identity.api_client_id)
    monkeypatch.setenv("MCP_CLIENT_ID", identity.mcp_client_id)
    monkeypatch.setenv("MCP_URL", base_url)
    monkeypatch.setattr(identity_module, "jwks_uri", lambda tenant_id: jwks_url)
    return base_url


@pytest.fixture
def server(listener: socket.socket, base_url: str) -> Iterator[FastMCP]:
    app = create_app()
    running = uvicorn.Server(uvicorn.Config(app, log_config=None))
    thread = threading.Thread(target=running.run, args=([listener],))
    thread.start()
    deadline = time.monotonic() + 10
    while not running.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert running.started
    yield app.state.fastmcp_server
    running.should_exit = True
    thread.join(timeout=10)
    assert not thread.is_alive()


@pytest.fixture
def token(
    identity: IdentitySettings,
    claims: Callable[..., dict[str, Any]],
    sign: Callable[[dict[str, Any]], str],
) -> str:
    return sign(claims(identity.mcp_client_id))


def initialize(base_url: str, **headers: str) -> httpx.Response:
    return httpx.post(
        f"{base_url}/mcp",
        json=INITIALIZE,
        headers={"Accept": "application/json, text/event-stream"} | headers,
    )


def call(base_url: str, token: str, tool: str, **arguments: Any) -> Any:
    async def request() -> Any:
        url = f"{base_url}/mcp"
        async with Client(url, auth=token, mode="2026-07-28", timeout=10) as client:
            return (await client.call_tool(tool, arguments)).data

    return asyncio.run(request())


@pytest.mark.usefixtures("server")
@pytest.mark.parametrize("audience", [None, "api"], ids=["no-token", "api-audience"])
def test_a_request_without_an_mcp_token_is_refused(
    audience: str | None,
    base_url: str,
    token: str,
    identity: IdentitySettings,
    claims: Callable[..., dict[str, Any]],
    sign: Callable[[dict[str, Any]], str],
) -> None:
    headers = (
        {"Authorization": f"Bearer {sign(claims(identity.api_client_id))}"}
        if audience
        else {}
    )
    assert initialize(base_url, **headers).status_code == 401
    assert initialize(base_url, Authorization=f"Bearer {token}").status_code == 200


@pytest.mark.usefixtures("server")
def test_the_protected_resource_document(
    base_url: str, identity: IdentitySettings
) -> None:
    document_url = f"{base_url}/.well-known/oauth-protected-resource/mcp"
    scope = f"api://{identity.mcp_client_id}/access_as_user"

    document = httpx.get(document_url).json()
    assert document["resource"] == f"{base_url}/mcp"
    assert document["authorization_servers"] == [issuer(identity.identity_tenant_id)]
    assert document["scopes_supported"] == [scope]
    assert document["bearer_methods_supported"] == ["header"]

    challenge = initialize(base_url).headers["WWW-Authenticate"]
    assert f'resource_metadata="{document_url}"' in challenge
    assert f'scope="{scope}"' in challenge


@pytest.mark.usefixtures("server")
def test_a_foreign_origin_is_refused(base_url: str, token: str) -> None:
    bearer = f"Bearer {token}"
    foreign = initialize(
        base_url, Authorization=bearer, Origin="https://foreign.example"
    )
    assert foreign.status_code == 403
    own = initialize(base_url, Authorization=bearer, Origin=base_url)
    assert own.status_code == 200


@pytest.mark.usefixtures("base_url")
@pytest.mark.parametrize(
    ("address", "host", "status"),
    [
        ("127.0.0.1", "127.0.0.1", 401),
        ("127.0.0.1", "foreign.example", 421),
        ("127.0.0.1", "10.0.0.5", 421),
        ("10.0.0.5", "10.0.0.5", 401),
        ("10.0.0.5", "foreign.example", 421),
    ],
)
def test_a_host_other_than_loopback_or_the_connections_own_address_is_refused(
    address: str, host: str, status: int
) -> None:
    """An admitted request goes on to the token check, which refuses it with 401."""

    async def post() -> httpx.Response:
        # ASGITransport gives the application the URL's host as the server's address.
        transport = httpx.ASGITransport(app=create_app())
        async with httpx.AsyncClient(transport=transport) as client:
            return await client.post(f"http://{address}/mcp", headers={"Host": host})

    assert asyncio.run(post()).status_code == status


@pytest.mark.usefixtures("server")
def test_a_handshake_client_gets_no_session_id(base_url: str, token: str) -> None:
    answer = initialize(base_url, Authorization=f"Bearer {token}")
    assert answer.status_code == 200
    assert "mcp-session-id" not in answer.headers


def test_a_tool_argument_of_another_type_is_refused(
    server: FastMCP, base_url: str, token: str
) -> None:
    @server.tool
    def echo(flag: bool) -> bool:
        return flag

    assert call(base_url, token, "echo", flag=True) is True
    with pytest.raises(ToolError, match="validation error"):
        call(base_url, token, "echo", flag="true")


def test_an_internal_error_is_masked(
    server: FastMCP, base_url: str, token: str
) -> None:
    @server.tool
    def fail() -> None:
        raise RuntimeError("internal detail")

    with pytest.raises(ToolError) as error:
        call(base_url, token, "fail")
    assert "internal detail" not in str(error.value)

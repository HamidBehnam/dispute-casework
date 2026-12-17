"""The MCP server: every MCP request needs a token Entra issued for this server; its
protected-resource metadata, which names that tenant and scope, is open."""

from fastmcp import FastMCP
from fastmcp.server.auth import RemoteAuthProvider
from fastmcp.server.http import StarletteWithLifespan
from pydantic import AnyHttpUrl
from pydantic_settings import BaseSettings, SettingsConfigDict

from dispute_casework.identity import (
    REQUIRED_SCOPE,
    IdentitySettings,
    issuer,
    mcp_token_verifier,
)


class McpSettings(BaseSettings):
    """MCP_URL, the base URL clients call the server at, from the environment."""

    model_config = SettingsConfigDict(frozen=True)

    mcp_url: AnyHttpUrl


def create_app() -> StarletteWithLifespan:
    identity = IdentitySettings()
    # A client asks Entra for the scope by this URI; the token's scp has the short name.
    scope_uri = f"api://{identity.mcp_client_id}/{REQUIRED_SCOPE}"
    server = FastMCP(
        "dispute-casework",
        auth=RemoteAuthProvider(
            token_verifier=mcp_token_verifier(identity),
            authorization_servers=[AnyHttpUrl(issuer(identity.identity_tenant_id))],
            base_url=McpSettings().mcp_url,
            scopes_supported=[scope_uri],
            challenge_scopes=[scope_uri],
        ),
        strict_input_validation=True,
        mask_error_details=True,
    )
    return server.http_app(stateless_http=True, host_origin_protection=True)

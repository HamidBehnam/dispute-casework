import asyncio
import socket
import uuid
from collections.abc import Iterator

import grpc
import pytest

from dispute_casework.api import create_app
from dispute_casework.authz import (
    PDP_ADDRESS,
    Case,
    allowed_labels,
    authorize,
    pdp_client,
    tier_for,
)
from dispute_casework.identity import IdentitySettings, Principal, Role

PREPARER = uuid.UUID(int=1)
OTHER_PREPARER = uuid.UUID(int=2)


def principal(*roles: Role, oid: uuid.UUID = PREPARER) -> Principal:
    return Principal(oid=oid, roles=frozenset(roles))


def case(preparer: uuid.UUID) -> Case:
    return Case(
        case_id="case-1",
        preparer_oid=preparer,
        status="in_review",
        writes_enabled=True,
    )


def authorize_at(
    who: Principal, action: str, on: Case, address: str = PDP_ADDRESS
) -> bool:
    async def ask() -> bool:
        async with pdp_client(address) as cerbos:
            return await authorize(cerbos, who, action, on)

    return asyncio.run(ask())


def labels_for(who: Principal) -> frozenset[str]:
    async def ask() -> frozenset[str]:
        async with pdp_client() as cerbos:
            return await allowed_labels(cerbos, who)

    return asyncio.run(ask())


@pytest.fixture
def silent_listener() -> Iterator[str]:
    """Accepts connections and never answers."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield f"127.0.0.1:{server.getsockname()[1]}"


@pytest.fixture
def closed_port() -> str:
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
    return f"127.0.0.1:{port}"


def test_authorize_returns_the_pdp_decision() -> None:
    assert authorize_at(principal("preparer"), "view", case(PREPARER))
    assert not authorize_at(principal("preparer"), "view", case(OTHER_PREPARER))


def test_a_principal_without_roles_is_refused() -> None:
    with pytest.raises(grpc.aio.AioRpcError) as refused:
        authorize_at(principal(), "view", case(PREPARER))
    assert refused.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    with pytest.raises(grpc.aio.AioRpcError) as refused:
        labels_for(principal())
    assert refused.value.code() == grpc.StatusCode.INVALID_ARGUMENT


def test_an_unreachable_pdp_raises(closed_port: str) -> None:
    with pytest.raises(grpc.aio.AioRpcError) as refused:
        authorize_at(principal("preparer"), "view", case(PREPARER), closed_port)
    assert refused.value.code() == grpc.StatusCode.UNAVAILABLE


def test_a_pdp_that_never_answers_raises(silent_listener: str) -> None:
    with pytest.raises(grpc.aio.AioRpcError) as refused:
        authorize_at(principal("preparer"), "view", case(PREPARER), silent_listener)
    assert refused.value.code() == grpc.StatusCode.DEADLINE_EXCEEDED


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        ("preparer", {"public", "restricted"}),
        ("approver", {"public", "restricted"}),
        ("restricted_viewer", {"public"}),
    ],
)
def test_allowed_labels_per_role(role: Role, expected: set[str]) -> None:
    assert labels_for(principal(role)) == expected


def test_tier_for_each_label_set() -> None:
    assert tier_for(frozenset({"public"})) == "tier_public"
    assert tier_for(frozenset({"public", "restricted"})) == "tier_full"


@pytest.mark.parametrize(
    "labels",
    [set(), {"restricted"}, {"public", "restricted", "internal"}],
    ids=["empty", "restricted-only", "unknown-label"],
)
def test_tier_for_refuses_other_sets(labels: set[str]) -> None:
    with pytest.raises(PermissionError):
        tier_for(frozenset(labels))


def test_the_application_holds_a_pdp_client_for_its_lifetime(
    monkeypatch: pytest.MonkeyPatch, identity: IdentitySettings
) -> None:
    monkeypatch.setenv("ORIGIN_HEADER_SECRET", "x" * 32)
    monkeypatch.setenv("IDENTITY_TENANT_ID", identity.identity_tenant_id)
    monkeypatch.setenv("API_CLIENT_ID", identity.api_client_id)
    monkeypatch.setenv("MCP_CLIENT_ID", identity.mcp_client_id)
    app = create_app()

    async def ask() -> bool:
        async with app.router.lifespan_context(app) as state:
            assert state is not None
            return await authorize(
                state["cerbos"], principal("preparer"), "view", case(PREPARER)
            )

    assert asyncio.run(ask())

import asyncio
import socket
import uuid
from collections.abc import Iterator
from unittest.mock import create_autospec

import grpc
import pytest
from cerbos.effect.v1.effect_pb2 import EFFECT_ALLOW
from cerbos.response.v1.response_pb2 import CheckResourcesResponse
from cerbos.sdk.grpc.client import AsyncCerbosClient
from test_policy import logged_output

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


def case(
    preparer: uuid.UUID,
    status: str = "in_review",
    *,
    case_id: str = "case-1",
    writes_enabled: bool = True,
) -> Case:
    return Case(case_id, preparer, status, writes_enabled)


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


def test_authorize_returns_the_pdp_decision() -> None:
    assert authorize_at(principal("preparer"), "view", case(PREPARER))
    assert not authorize_at(principal("preparer"), "view", case(OTHER_PREPARER))


@pytest.mark.parametrize(
    ("action", "status"), [("approve", "awaiting_approval"), ("execute", "approved")]
)
def test_authorize_asks_with_the_write_switch(action: str, status: str) -> None:
    approver = principal("approver")
    switched_on = case(OTHER_PREPARER, status, writes_enabled=True)
    switched_off = case(OTHER_PREPARER, status, writes_enabled=False)
    assert authorize_at(approver, action, switched_on)
    assert not authorize_at(approver, action, switched_off)


def test_a_kill_switch_denial_is_logged_under_its_case() -> None:
    case_id = str(uuid.uuid4())
    switched_off = case(
        OTHER_PREPARER, "awaiting_approval", case_id=case_id, writes_enabled=False
    )
    assert not authorize_at(principal("approver"), "approve", switched_off)

    output = logged_output(
        lambda record: record["checkResources"]["outputs"][0]["resourceId"] == case_id
    )
    assert output["actions"]["approve"]["effect"] == "EFFECT_DENY"


def test_a_principal_without_roles_is_refused() -> None:
    with pytest.raises(grpc.aio.AioRpcError) as refused:
        authorize_at(principal(), "view", case(PREPARER))
    assert refused.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    with pytest.raises(grpc.aio.AioRpcError) as refused:
        labels_for(principal())
    assert refused.value.code() == grpc.StatusCode.INVALID_ARGUMENT


def test_a_label_without_an_effect_is_not_allowed() -> None:
    Result = CheckResourcesResponse.ResultEntry
    cerbos = create_autospec(AsyncCerbosClient, instance=True)
    cerbos.check_resources.return_value = CheckResourcesResponse(
        results=[
            Result(
                resource=Result.Resource(id="public"), actions={"read": EFFECT_ALLOW}
            ),
            Result(resource=Result.Resource(id="restricted")),
        ]
    )
    assert asyncio.run(allowed_labels(cerbos, principal("preparer"))) == {"public"}


def test_an_unreachable_pdp_raises(closed_port: str) -> None:
    with pytest.raises(grpc.aio.AioRpcError) as refused:
        authorize_at(principal("preparer"), "view", case(PREPARER), closed_port)
    assert refused.value.code() == grpc.StatusCode.UNAVAILABLE


def test_a_pdp_that_never_answers_raises(silent_listener: str) -> None:
    with pytest.raises(grpc.aio.AioRpcError) as refused:
        authorize_at(principal("preparer"), "view", case(PREPARER), silent_listener)
    assert refused.value.code() == grpc.StatusCode.DEADLINE_EXCEEDED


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


def test_the_lifespan_state_carries_a_pdp_client(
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

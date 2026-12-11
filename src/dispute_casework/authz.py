"""Questions to the policy decision point: case actions and readable access labels."""

from dataclasses import dataclass
from uuid import UUID

from cerbos.effect.v1.effect_pb2 import EFFECT_ALLOW
from cerbos.engine.v1 import engine_pb2
from cerbos.request.v1.request_pb2 import CheckResourcesRequest
from cerbos.response.v1.response_pb2 import CheckResourcesResponse
from cerbos.sdk.grpc.client import AsyncCerbosClient
from google.protobuf.struct_pb2 import Value

from dispute_casework.identity import Principal

PDP_ADDRESS = "127.0.0.1:3593"
PDP_TIMEOUT_SECONDS = 5
ACCESS_LABELS = ("public", "restricted")
TIER_FOR_LABELS = {
    frozenset({"public"}): "tier_public",
    frozenset({"public", "restricted"}): "tier_full",
}


@dataclass(frozen=True)
class Case:
    """Built by the caller from the case row and the flag store, never the request."""

    case_id: str
    preparer_oid: UUID
    status: str
    writes_enabled: bool


def pdp_client(address: str = PDP_ADDRESS) -> AsyncCerbosClient:
    """Without wait_for_ready, so a PDP that is down raises UNAVAILABLE at once.

    Every refusal (no role, a PDP down or one that never answers) raises
    grpc.aio.AioRpcError and is never read as a decision.
    """
    return AsyncCerbosClient(address, timeout_secs=PDP_TIMEOUT_SECONDS)


def pdp_principal(principal: Principal) -> engine_pb2.Principal:
    return engine_pb2.Principal(id=str(principal.oid), roles=sorted(principal.roles))


async def authorize(
    cerbos: AsyncCerbosClient, principal: Principal, action: str, case: Case
) -> bool:
    resource = engine_pb2.Resource(
        kind="case",
        id=case.case_id,
        attr={
            "preparer": Value(string_value=str(case.preparer_oid)),
            "status": Value(string_value=case.status),
            "writes_enabled": Value(bool_value=case.writes_enabled),
        },
    )
    allowed: bool = await cerbos.is_allowed(action, pdp_principal(principal), resource)
    return allowed


async def allowed_labels(
    cerbos: AsyncCerbosClient, principal: Principal
) -> frozenset[str]:
    response: CheckResourcesResponse = await cerbos.check_resources(
        pdp_principal(principal),
        [
            CheckResourcesRequest.ResourceEntry(
                actions=["read"],
                resource=engine_pb2.Resource(kind="access_label", id=label),
            )
            for label in ACCESS_LABELS
        ],
    )
    return frozenset(
        result.resource.id
        for result in response.results
        if result.actions["read"] == EFFECT_ALLOW
    )


def tier_for(labels: frozenset[str]) -> str:
    """The database role whose row security shows exactly these labels."""
    if labels not in TIER_FOR_LABELS:
        raise PermissionError(f"no tier reads exactly {sorted(labels)}")
    return TIER_FOR_LABELS[labels]

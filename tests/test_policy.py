import json
import re
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml
from cerbos.effect.v1.effect_pb2 import EFFECT_ALLOW, EFFECT_DENY
from cerbos.engine.v1.engine_pb2 import Principal, Resource
from cerbos.request.v1.request_pb2 import CheckResourcesRequest
from cerbos.response.v1.response_pb2 import CheckResourcesResponse
from cerbos.sdk.grpc.client import CerbosClient
from google.protobuf import struct_pb2

from dispute_casework.authz import PDP_ADDRESS

ROOT = Path(__file__).parents[1]
FIXTURE_PDP = "127.0.0.1:3595"
SERVER_ARGS = [
    "server",
    "--set=storage.disk.directory=/policies",
    "--set=engine.strictEvaluation=true",
    "--set=schema.enforcement=reject",
    "--set=audit.enabled=true",
    "--set=audit.backend=file",
    "--set=audit.file.path=stdout",
    "--set=audit.decisionLogsEnabled=true",
]
WATCH_OFF = "--set=storage.disk.watchForChanges=false"
VALID_CASE = {
    "preparer": "preparer-1",
    "status": "awaiting_approval",
    "writes_enabled": True,
}
DECISION_LOG_WAIT_SECONDS = 10


def attributes(values: Mapping[str, Any]) -> Mapping[str, struct_pb2.Value]:
    struct = struct_pb2.Struct()
    struct.update(values)
    return struct.fields


def check(
    cerbos: CerbosClient,
    principal: Principal,
    resource: Resource,
    action: str,
) -> CheckResourcesResponse:
    entry = CheckResourcesRequest.ResourceEntry(actions=[action], resource=resource)
    response: CheckResourcesResponse = cerbos.check_resources(principal, [entry])
    return response


def viewer(principal_attributes: Mapping[str, Any]) -> Principal:
    return Principal(
        id="viewer-1",
        roles=["restricted_viewer"],
        attr=attributes(principal_attributes),
    )


def case(case_attributes: Mapping[str, Any]) -> Resource:
    return Resource(kind="case", id="case-1", attr=attributes(case_attributes))


def public_label(label_attributes: Mapping[str, Any]) -> Resource:
    return Resource(kind="access_label", id="public", attr=attributes(label_attributes))


@pytest.fixture(scope="module")
def cerbos() -> Iterator[CerbosClient]:
    with CerbosClient(PDP_ADDRESS) as client:
        yield client


def deployed_cerbos() -> dict[str, Any]:
    """The cerbos container of infra/app/main.tf, under compose.yaml's keys."""
    main_tf = (ROOT / "infra" / "app" / "main.tf").read_text()
    [container] = re.findall(r'name\s*=\s*"cerbos"\n(.*?)\w+_probe {', main_tf, re.S)
    [image_local] = re.findall(r"image\s*=\s*local\.(\w+)", container)
    [image] = re.findall(rf'{image_local}\s*=\s*"(.*?)"\n', main_tf)
    [args] = re.findall(r"args\s*=\s*\[(.*?)\]", container, re.S)
    env = re.findall(r'env {\s*name\s*=\s*"(.*?)"\s*value\s*=\s*"(.*?)"', container)
    return {
        "image": image,
        "command": re.findall(r'"(.*?)"', args),
        "environment": dict(env),
    }


def test_pdp_flags_match_the_deployed_container() -> None:
    """All but one: only the deployed PDP does not watch its policy files."""
    services = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]
    deployed = deployed_cerbos()
    assert deployed["command"] == [*SERVER_ARGS, WATCH_OFF]
    assert deployed["environment"] == {"CERBOS_NO_TELEMETRY": "1"}
    for name in ("cerbos", "cerbos-fixture"):
        assert services[name]["command"] == SERVER_ARGS
        assert services[name]["image"] == deployed["image"]
        assert services[name]["environment"] == deployed["environment"]


def test_strict_evaluation_on_the_running_pdp() -> None:
    """The fixture's DENY rule reads an attribute; without it the condition errors."""
    user = Principal(id="user-1", roles=["user"])
    with CerbosClient(FIXTURE_PDP) as fixture:

        def effect(probe_attributes: Mapping[str, Any]) -> int:
            probe = Resource(
                kind="strictness_probe", id="probe", attr=attributes(probe_attributes)
            )
            return check(fixture, user, probe, "read").results[0].actions["read"]

        assert effect({"absent": "y"}) == EFFECT_ALLOW
        assert effect({}) == EFFECT_DENY


UNKNOWN_ATTRIBUTE = {"colour": "red"}
Request = Callable[[dict[str, Any]], tuple[Principal, Resource, str]]
REQUESTS_WITH_EXTRA: dict[str, Request] = {
    "case": lambda extra: (viewer({}), case(VALID_CASE | extra), "view"),
    "access_label": lambda extra: (viewer({}), public_label(extra), "read"),
    "principal-case": lambda extra: (viewer(extra), case(VALID_CASE), "view"),
    "principal-label": lambda extra: (viewer(extra), public_label({}), "read"),
}


@pytest.mark.parametrize(
    "request_with", REQUESTS_WITH_EXTRA.values(), ids=REQUESTS_WITH_EXTRA.keys()
)
def test_unknown_attribute_rejected(
    cerbos: CerbosClient, request_with: Request
) -> None:
    principal, resource, action = request_with({})
    control = check(cerbos, principal, resource, action).results[0]
    assert control.actions[action] == EFFECT_ALLOW
    assert not control.validation_errors

    principal, resource, action = request_with(UNKNOWN_ATTRIBUTE)
    result = check(cerbos, principal, resource, action).results[0]
    assert result.actions[action] == EFFECT_DENY
    assert any("colour" in error.message for error in result.validation_errors)


def assert_rejected_naming(
    cerbos: CerbosClient, case_attributes: dict[str, Any], name: str
) -> None:
    control = check(cerbos, viewer({}), case(VALID_CASE), "view").results[0]
    assert control.actions["view"] == EFFECT_ALLOW

    result = check(cerbos, viewer({}), case(case_attributes), "view").results[0]
    assert result.actions["view"] == EFFECT_DENY
    assert any(
        name in f"{error.path} {error.message}" for error in result.validation_errors
    )


@pytest.mark.parametrize("name", ["preparer", "status", "writes_enabled"])
def test_missing_attribute_rejected(cerbos: CerbosClient, name: str) -> None:
    without = {key: value for key, value in VALID_CASE.items() if key != name}
    assert_rejected_naming(cerbos, without, name)


@pytest.mark.parametrize(
    ("name", "value"),
    [("preparer", 1), ("status", "pending"), ("writes_enabled", "true")],
    ids=["preparer", "status", "writes_enabled"],
)
def test_wrong_type_rejected(cerbos: CerbosClient, name: str, value: Any) -> None:
    assert_rejected_naming(cerbos, VALID_CASE | {name: value}, name)


def decision_logged(matches: Callable[[dict[str, Any]], bool]) -> dict[str, Any] | None:
    logs = subprocess.run(
        ["docker", "compose", "logs", "--no-log-prefix", "cerbos"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    for line in logs.splitlines():
        record: dict[str, Any] = json.loads(line)
        if record.get("log.kind") == "decision" and matches(record):
            return record
    return None


def logged_output(matches: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
    """The one answer of the first matching decision, waiting for it to be logged."""
    deadline = time.monotonic() + DECISION_LOG_WAIT_SECONDS
    while (record := decision_logged(matches)) is None:
        assert time.monotonic() < deadline, "no decision log line for the call"
        time.sleep(0.5)
    outputs: list[dict[str, Any]] = record["checkResources"]["outputs"]
    [output] = outputs
    return output


def test_a_denial_is_logged(cerbos: CerbosClient) -> None:
    response = check(cerbos, viewer({}), case(VALID_CASE), "approve")
    assert response.results[0].actions["approve"] == EFFECT_DENY

    output = logged_output(lambda record: record["callId"] == response.cerbos_call_id)
    assert output["actions"]["approve"]["effect"] == "EFFECT_DENY"

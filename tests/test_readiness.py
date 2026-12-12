import asyncio
import re
import socket
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest
import yaml
from cerbos.effect.v1.effect_pb2 import EFFECT_DENY
from cerbos.engine.v1 import engine_pb2
from cerbos.request.v1.request_pb2 import AuxData, CheckResourcesRequest
from cerbos.response.v1.response_pb2 import CheckResourcesResponse
from cerbos.sdk.grpc.client import AsyncCerbosClient
from fastapi import FastAPI
from google.protobuf import json_format
from test_policy import FIXTURE_PDP

from dispute_casework import api
from dispute_casework.authz import PDP_ADDRESS
from dispute_casework.policy_check import SUITES, matrix_failures

Question = tuple[Any, ...]


def case(case_id: str, preparer: str) -> dict[str, Any]:
    return {
        "kind": "case",
        "id": case_id,
        "attr": {"preparer": preparer, "status": "in_review", "writes_enabled": True},
    }


def suite(**test: Any) -> dict[str, Any]:
    """One test of a preparer viewing their own case, with the given overrides."""
    return {
        "name": "Probe",
        "principals": {
            "preparer": {"id": "preparer-1", "roles": ["preparer"]},
            "approver": {"id": "approver-1", "roles": ["approver"]},
        },
        "resources": {
            "own": case("own", "preparer-1"),
            "others": case("others", "preparer-2"),
        },
        "tests": [
            {
                "name": "view",
                "input": {
                    "principals": ["preparer"],
                    "resources": ["own"],
                    "actions": ["view"],
                },
                "expected": [
                    {
                        "principal": "preparer",
                        "resource": "own",
                        "actions": {"view": "EFFECT_ALLOW"},
                    }
                ],
            }
            | test
        ],
    }


def write_suite(directory: Path, content: dict[str, Any]) -> Path:
    (directory / "probe_test.yaml").write_text(yaml.safe_dump(content))
    return directory


def failures_at(address: str, suites: Path = SUITES) -> list[str]:
    async def ask() -> list[str]:
        async with AsyncCerbosClient(address) as cerbos:
            return await matrix_failures(cerbos, suites)

    return asyncio.run(ask())


def start(address: str, monkeypatch: pytest.MonkeyPatch, limit: float = 30) -> None:
    """Runs the application's start-up against the PDP at address.

    A start that outlives its limit by 10 s fails the test rather than hanging it.
    """
    monkeypatch.setattr(api, "PDP_ADDRESS", address)
    monkeypatch.setattr(api, "PDP_START_SECONDS", limit)

    async def run() -> None:
        async with api.lifespan(FastAPI()):
            pass

    async def bounded() -> None:
        task = asyncio.create_task(run())
        if not (await asyncio.wait({task}, timeout=limit + 10))[0]:
            task.cancel()
            pytest.fail(f"the start did not end within {limit + 10} s")
        task.result()

    asyncio.run(bounded())


def pipe(source: socket.socket, target: socket.socket) -> None:
    while data := source.recv(65536):
        target.sendall(data)
    target.shutdown(socket.SHUT_WR)


def forward(client: socket.socket) -> None:
    host, port = PDP_ADDRESS.split(":")
    with client, socket.create_connection((host, int(port))) as upstream:
        back = threading.Thread(target=pipe, args=(upstream, client), daemon=True)
        back.start()
        pipe(client, upstream)
        back.join()


@pytest.fixture
def late_pdp(closed_port: str) -> str:
    """Starts listening 2 s from now and forwards each connection to the policy PDP."""
    host, port = closed_port.split(":")

    def serve() -> None:
        time.sleep(2)
        with socket.create_server((host, int(port))) as server:
            while True:
                client, _ = server.accept()
                threading.Thread(target=forward, args=(client,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    return closed_port


def test_the_matrix_holds_on_the_live_pdp() -> None:
    assert failures_at(PDP_ADDRESS) == []


def test_start_is_refused_on_a_pdp_that_fails_the_matrix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(RuntimeError) as refused:
        start(FIXTURE_PDP, monkeypatch)
    assert (
        "CaseDecisions/approve-own-waiting: approver approvers_own_waiting approve:"
        " expected EFFECT_DENY, got EFFECT_ALLOW" in str(refused.value)
    )


def test_start_is_refused_when_no_pdp_listens(
    closed_port: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(TimeoutError):
        start(closed_port, monkeypatch, limit=2)


@pytest.mark.block_network(allowed_hosts=["127.0.0.1"])
def test_start_waits_for_a_pdp_that_answers_later(
    late_pdp: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(late_pdp, monkeypatch)


def question(
    principal: dict[str, Any], resource: dict[str, Any], action: str
) -> Question:
    """A question by its full content; 42 and 42.0 compare equal, as in the PDP."""
    return (
        principal["id"],
        tuple(sorted(principal["roles"])),
        tuple(sorted(principal.get("attr", {}).items())),
        resource["kind"],
        resource["id"],
        tuple(sorted(resource.get("attr", {}).items())),
        action,
    )


class RecordingClient(AsyncCerbosClient):
    def __init__(self, host: str) -> None:
        super().__init__(host)
        self.questions: Counter[Question] = Counter()

    async def check_resources(
        self,
        principal: engine_pb2.Principal,
        resources: list[CheckResourcesRequest.ResourceEntry],
        request_id: str | None = None,
        aux_data: AuxData | None = None,
    ) -> CheckResourcesResponse:
        for entry in resources:
            for action in entry.actions:
                self.questions[
                    question(
                        json_format.MessageToDict(principal),
                        json_format.MessageToDict(entry.resource),
                        action,
                    )
                ] += 1
        response: CheckResourcesResponse = await super().check_resources(
            principal, resources, request_id, aux_data
        )
        return response


def test_the_gate_asks_every_case_of_every_suite() -> None:
    written: Counter[Question] = Counter()
    for path in SUITES.iterdir():
        content = yaml.safe_load(path.read_text())
        for test in content["tests"]:
            for principal in test["input"]["principals"]:
                for resource in test["input"]["resources"]:
                    for action in test["input"]["actions"]:
                        written[
                            question(
                                content["principals"][principal],
                                content["resources"][resource],
                                action,
                            )
                        ] += 1

    async def ask() -> Counter[Question]:
        cerbos = RecordingClient(PDP_ADDRESS)
        async with cerbos:
            assert await matrix_failures(cerbos) == []
        return cerbos.questions

    assert asyncio.run(ask()) == written


UNKNOWN_KEY = (json_format.ParseError, 'has no field named "colour"')


def unhonoured(message: str, field: str) -> tuple[type[Exception], str]:
    return ValueError, f"{message} sets ['{field}']"


REFUSED_KEYS: dict[str, tuple[str, dict[str, Any], tuple[type[Exception], str]]] = {
    "suite-unknown": ("suite", {"colour": "red"}, UNKNOWN_KEY),
    "suite-skip": ("suite", {"skip": True}, unhonoured("TestSuite", "skip")),
    "suite-skip-reason": (
        "suite",
        {"skipReason": "x"},
        unhonoured("TestSuite", "skip_reason"),
    ),
    "suite-aux-data": (
        "suite",
        {"auxData": {"token": {"jwt": {"sub": "x"}}}},
        unhonoured("TestSuite", "aux_data"),
    ),
    "suite-options": (
        "suite",
        {"options": {"lenientScopeSearch": True}},
        unhonoured("TestSuite", "options"),
    ),
    "suite-json-schema": (
        "suite",
        {"$schema": "x"},
        unhonoured("TestSuite", "json_schema"),
    ),
    "suite-principal-groups": (
        "suite",
        {"principalGroups": {"staff": {"principals": ["preparer"]}}},
        unhonoured("TestSuite", "principal_groups"),
    ),
    "suite-resource-groups": (
        "suite",
        {"resourceGroups": {"cases": {"resources": ["own"]}}},
        unhonoured("TestSuite", "resource_groups"),
    ),
    "test-unknown": ("test", {"colour": "red"}, UNKNOWN_KEY),
    "test-skip": ("test", {"skip": True}, unhonoured("TestTable", "skip")),
    "test-skip-reason": (
        "test",
        {"skipReason": "x"},
        unhonoured("TestTable", "skip_reason"),
    ),
    "test-options": (
        "test",
        {"options": {"lenientScopeSearch": True}},
        unhonoured("TestTable", "options"),
    ),
    "input-unknown": ("input", {"colour": "red"}, UNKNOWN_KEY),
    "input-aux-data": ("input", {"auxData": "token"}, unhonoured("Input", "aux_data")),
    "input-principal-groups": (
        "input",
        {"principalGroups": ["staff"]},
        unhonoured("Input", "principal_groups"),
    ),
    "input-resource-groups": (
        "input",
        {"resourceGroups": ["cases"]},
        unhonoured("Input", "resource_groups"),
    ),
    "expectation-unknown": ("expectation", {"colour": "red"}, UNKNOWN_KEY),
    "expectation-outputs": (
        "expectation",
        {"outputs": [{"action": "view", "expected": [{"src": "x", "val": 1}]}]},
        unhonoured("Expectation", "outputs"),
    ),
    "expectation-principals": (
        "expectation",
        {"principals": ["preparer"]},
        unhonoured("Expectation", "principals"),
    ),
    "expectation-resources": (
        "expectation",
        {"resources": ["own"]},
        unhonoured("Expectation", "resources"),
    ),
    "expectation-principal-groups": (
        "expectation",
        {"principalGroups": ["staff"]},
        unhonoured("Expectation", "principal_groups"),
    ),
    "expectation-resource-groups": (
        "expectation",
        {"resourceGroups": ["cases"]},
        unhonoured("Expectation", "resource_groups"),
    ),
}


@pytest.mark.parametrize(
    ("level", "field", "refusal"), REFUSED_KEYS.values(), ids=REFUSED_KEYS.keys()
)
def test_the_replay_refuses_a_key_it_does_not_honour(
    tmp_path: Path,
    level: str,
    field: dict[str, Any],
    refusal: tuple[type[Exception], str],
) -> None:
    content = suite()
    test = content["tests"][0]
    {
        "suite": content,
        "test": test,
        "input": test["input"],
        "expectation": test["expected"][0],
    }[level].update(field)
    error, message = refusal
    with pytest.raises(error, match=re.escape(message)):
        failures_at(PDP_ADDRESS, write_suite(tmp_path, content))


def test_a_denial_of_an_expected_allow_is_a_failure(tmp_path: Path) -> None:
    probe = suite()
    probe["resources"]["own"] = case("own", "preparer-2")
    assert failures_at(PDP_ADDRESS, write_suite(tmp_path, probe)) == [
        "Probe/view: preparer own view: expected EFFECT_ALLOW, got EFFECT_DENY"
    ]


def test_each_principal_of_a_test_is_asked(tmp_path: Path) -> None:
    """The policy PDP lets the preparer view their case in review, not the approver."""
    probe = suite(
        input={
            "principals": ["preparer", "approver"],
            "resources": ["own"],
            "actions": ["view"],
        }
    )
    assert failures_at(PDP_ADDRESS, write_suite(tmp_path, probe)) == []


def test_an_unlisted_action_expects_deny(tmp_path: Path) -> None:
    probe = suite(
        input={
            "principals": ["preparer"],
            "resources": ["own"],
            "actions": ["view", "approve"],
        }
    )
    assert failures_at(FIXTURE_PDP, write_suite(tmp_path, probe)) == [
        "Probe/view: preparer own approve: expected EFFECT_DENY, got EFFECT_ALLOW"
    ]


def test_an_unlisted_pair_expects_deny(tmp_path: Path) -> None:
    probe = suite(
        input={
            "principals": ["preparer", "approver"],
            "resources": ["own"],
            "actions": ["view"],
        }
    )
    assert failures_at(FIXTURE_PDP, write_suite(tmp_path, probe)) == [
        "Probe/view: approver own view: expected EFFECT_DENY, got EFFECT_ALLOW"
    ]


@pytest.mark.parametrize("written", [False, True], ids=["no-suite-file", "no-case"])
def test_a_missing_suite_is_a_failure(tmp_path: Path, written: bool) -> None:
    if written:
        write_suite(tmp_path, suite() | {"tests": []})
    with pytest.raises(ValueError, match="no policy test case"):
        failures_at(PDP_ADDRESS, tmp_path)


def test_results_are_matched_by_position(tmp_path: Path) -> None:
    probe = suite(
        input={
            "principals": ["preparer"],
            "resources": ["own", "others"],
            "actions": ["view"],
        },
        expected=[
            {
                "principal": "preparer",
                "resource": "own",
                "actions": {"view": "EFFECT_ALLOW"},
            },
            {
                "principal": "preparer",
                "resource": "others",
                "actions": {"view": "EFFECT_DENY"},
            },
        ],
    )
    probe["resources"]["others"]["id"] = "own"
    assert failures_at(PDP_ADDRESS, write_suite(tmp_path, probe)) == []


@pytest.mark.parametrize(("answered", "length"), [(1, "shorter"), (3, "longer")])
def test_an_answer_of_another_length_than_the_question_is_refused(
    tmp_path: Path, answered: int, length: str
) -> None:
    probe = suite(
        input={
            "principals": ["preparer"],
            "resources": ["own", "others"],
            "actions": ["view"],
        },
        expected=[],
    )
    denied = CheckResourcesResponse.ResultEntry(actions={"view": EFFECT_DENY})
    cerbos = create_autospec(AsyncCerbosClient, instance=True)
    cerbos.check_resources.return_value = CheckResourcesResponse(
        results=[denied] * answered
    )
    with pytest.raises(ValueError, match=length):
        asyncio.run(matrix_failures(cerbos, write_suite(tmp_path, probe)))


def suite_of(count: int, kind: str) -> dict[str, Any]:
    """One test of this many resources or actions, every one expected to be denied."""
    probe = suite(expected=[])
    names = [f"{kind}-{n}" for n in range(count)]
    if kind == "resources":
        probe["resources"] |= {name: case(name, "preparer-1") for name in names}
    probe["tests"][0]["input"][kind] = names
    return probe


@pytest.mark.parametrize("kind", ["resources", "actions"])
def test_a_test_at_the_request_limit_is_asked_in_full(
    tmp_path: Path, kind: str
) -> None:
    """The fixture PDP allows everything, so each case asked is one failure."""
    suites = write_suite(tmp_path, suite_of(50, kind))
    assert len(failures_at(FIXTURE_PDP, suites)) == 50


@pytest.mark.parametrize("over", ["resources", "actions"])
def test_a_test_over_the_request_limit_is_refused(tmp_path: Path, over: str) -> None:
    with pytest.raises(ValueError, match="over the request limit of 50"):
        failures_at(PDP_ADDRESS, write_suite(tmp_path, suite_of(51, over)))

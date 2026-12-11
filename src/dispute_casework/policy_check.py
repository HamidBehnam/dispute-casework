"""The package's policy test suites, asked of a running policy decision point.

Each suite is read into the vendor's TestSuite message, which refuses an unknown
key. A field the replay does not honour (skip, auxData, groups, outputs and the
like) is refused rather than ignored, so no test is asked in another form than
the one it is written in. As in `cerbos compile`, an action or a principal and
resource pair that a test's expectations do not list is expected to be denied.
"""

from pathlib import Path

import yaml
from cerbos.effect.v1.effect_pb2 import EFFECT_DENY, Effect
from cerbos.policy.v1.policy_pb2 import TestSuite
from cerbos.request.v1.request_pb2 import CheckResourcesRequest
from cerbos.sdk.grpc.client import AsyncCerbosClient
from google.protobuf import json_format
from google.protobuf.message import Message

SUITES = Path(__file__).parent / "policies" / "tests"
# The server's default batch limit: 50 resources per request, 50 actions each.
REQUEST_LIMIT = 50
HONOURED_FIELDS = {
    "cerbos.policy.v1.TestSuite": {
        "name",
        "description",
        "principals",
        "resources",
        "tests",
    },
    "cerbos.policy.v1.TestTable": {"name", "description", "input", "expected"},
    "cerbos.policy.v1.TestTable.Input": {"principals", "resources", "actions"},
    "cerbos.policy.v1.TestTable.Expectation": {"principal", "resource", "actions"},
}


def refuse_unhonoured_fields(message: Message) -> None:
    descriptor = message.DESCRIPTOR
    unhonoured = {field.name for field, _ in message.ListFields()} - HONOURED_FIELDS[
        descriptor.full_name
    ]
    if unhonoured:
        raise ValueError(f"{descriptor.name} sets {sorted(unhonoured)}")


def read_suite(path: Path) -> TestSuite:
    suite = json_format.ParseDict(yaml.safe_load(path.read_text()), TestSuite())
    refuse_unhonoured_fields(suite)
    for test in suite.tests:
        refuse_unhonoured_fields(test)
        refuse_unhonoured_fields(test.input)
        for expectation in test.expected:
            refuse_unhonoured_fields(expectation)
    return suite


async def matrix_failures(
    cerbos: AsyncCerbosClient, suites: Path = SUITES
) -> list[str]:
    """Every case of every suite whose answer differs from its expected effect."""
    failures = []
    cases = 0
    for path in sorted(suites.glob("*_test.yaml")):
        suite = read_suite(path)
        for test in suite.tests:
            name = f"{suite.name}/{test.name}"
            actions = list(test.input.actions)
            if (
                len(test.input.resources) > REQUEST_LIMIT
                or len(actions) > REQUEST_LIMIT
            ):
                raise ValueError(f"{name} is over the request limit of {REQUEST_LIMIT}")
            expected = {
                (expectation.principal, expectation.resource, action): effect
                for expectation in test.expected
                for action, effect in expectation.actions.items()
            }
            for principal in test.input.principals:
                response = await cerbos.check_resources(
                    suite.principals[principal],
                    [
                        CheckResourcesRequest.ResourceEntry(
                            actions=actions, resource=suite.resources[resource]
                        )
                        for resource in test.input.resources
                    ],
                )
                # Results come back in the order the resources were sent.
                for resource, result in zip(
                    test.input.resources, response.results, strict=True
                ):
                    for action in actions:
                        cases += 1
                        want = expected.get((principal, resource, action), EFFECT_DENY)
                        got = result.actions[action]
                        if got != want:
                            failures.append(
                                f"{name}: {principal} {resource} {action}:"
                                f" expected {Effect.Name(want)}, got {Effect.Name(got)}"
                            )
    if cases == 0:
        raise ValueError(f"no policy test case in {suites}")
    return failures

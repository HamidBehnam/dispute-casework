"""The PDP's answers against row security and the tiers, for every role set.

Not compared: the allow-list, which only row security reads (every principal
here is on it); the decisions' status conditions, which row security's write
policies take on with the approval route; and writes_enabled, which only the
PDP reads.
"""

import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from typing import Any

import grpc
import psycopg
import pytest
from psycopg import Connection
from test_app_tables import (
    APPROVER,
    OTHER_CASE,
    OTHER_PREPARER,
    PREPARER,
    PREPARER_CASES,
    VIEWER,
    acting_as,
    insert,
    visible,
)
from test_authz import authorize_at, labels_for

from dispute_casework.authz import ACCESS_LABELS, Case, tier_for
from dispute_casework.corpus import DEFAULT_SNAPSHOT_DIR, SNAPSHOT_DIR, load
from dispute_casework.database import DatabaseSettings, connect
from dispute_casework.foundry import FoundrySettings
from dispute_casework.identity import Principal, Role

ROLE_SETS: list[tuple[Role, ...]] = [
    (),
    ("preparer",),
    ("approver",),
    ("restricted_viewer",),
    ("preparer", "approver"),
    ("preparer", "restricted_viewer"),
    ("approver", "restricted_viewer"),
    ("preparer", "approver", "restricted_viewer"),
]
PRINCIPALS = {
    "preparer": PREPARER,
    "other-preparer": OTHER_PREPARER,
    "approver": APPROVER,
    "viewer": VIEWER,
}
SEEDED_CASES = [(case, PREPARER, status) for status, case in PREPARER_CASES.items()] + [
    (OTHER_CASE, OTHER_PREPARER, "intake")
]
SOMEONE_ELSE = uuid.UUID(int=7)
BOTH_LABELS = {"public", "restricted"}
LABELS_PER_ROLE_SET: dict[tuple[Role, ...], set[str]] = {
    ("preparer",): BOTH_LABELS,
    ("approver",): BOTH_LABELS,
    ("restricted_viewer",): {"public"},
    ("preparer", "approver"): BOTH_LABELS,
    ("preparer", "restricted_viewer"): BOTH_LABELS,
    ("approver", "restricted_viewer"): BOTH_LABELS,
    ("preparer", "approver", "restricted_viewer"): BOTH_LABELS,
}


def role_set_id(roles: tuple[Role, ...]) -> str:
    return "+".join(roles) or "no-role"


each_principal = pytest.mark.parametrize(
    "oid", PRINCIPALS.values(), ids=PRINCIPALS.keys()
)
each_role_set = pytest.mark.parametrize("roles", ROLE_SETS, ids=role_set_id)
each_labelled_role_set = pytest.mark.parametrize(
    ("roles", "expected"),
    LABELS_PER_ROLE_SET.items(),
    ids=[role_set_id(roles) for roles in LABELS_PER_ROLE_SET],
)


@pytest.fixture(scope="module", autouse=True)
def seeded(superuser: DatabaseSettings) -> Iterator[None]:
    """The allow-list and the case rows, written past row security."""
    with connect(superuser) as connection:
        connection.cursor().executemany(
            "INSERT INTO app.allowed_users (oid) VALUES (%s)",
            [(oid,) for oid in PRINCIPALS.values()],
        )
        connection.cursor().executemany(
            "INSERT INTO app.cases (case_id, preparer_oid, status) VALUES (%s, %s, %s)",
            SEEDED_CASES,
        )
    yield
    with connect(superuser) as connection:
        connection.execute(
            "TRUNCATE app.approvals, app.audit_events, app.actions, app.cases,"
            " app.allowed_users"
        )


@pytest.fixture(scope="module")
def both_labels_loaded(
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
    settings: FoundrySettings,
) -> Iterator[None]:
    """The default snapshot, which holds both labels; then the step-2 one again."""
    with loader_grant():
        load(database, DEFAULT_SNAPSHOT_DIR, settings)
    yield
    with loader_grant():
        load(database, SNAPSHOT_DIR, settings)


def case_for(case_id: uuid.UUID | str, preparer: uuid.UUID, status: str) -> Case:
    return Case(str(case_id), preparer, status, writes_enabled=True)


def pdp_allows(who: Principal, action: str, cases: list[Case]) -> set[str]:
    return {case.case_id for case in cases if authorize_at(who, action, case)}


def assert_refused(who: Principal, action: str, cases: list[Case]) -> None:
    for case in cases:
        with pytest.raises(grpc.aio.AioRpcError) as refused:
            authorize_at(who, action, case)
        assert refused.value.code() == grpc.StatusCode.INVALID_ARGUMENT


def creates(connection: Connection[Any], preparer: uuid.UUID) -> bool:
    """Whether row security lets the principal insert a case for this preparer."""
    try:
        with connection.transaction():
            insert(connection, "app.cases", preparer)
    except psycopg.errors.InsufficientPrivilege:
        return False
    return True


@each_principal
@each_role_set
def test_case_visibility_matches_row_security(
    database: DatabaseSettings, oid: uuid.UUID, roles: tuple[Role, ...]
) -> None:
    who = Principal(oid=oid, roles=frozenset(roles))
    cases = [case_for(*case) for case in SEEDED_CASES]
    with acting_as(database, oid, *roles) as connection:
        shown = {str(case) for case in visible(connection, "app.cases", "case_id")}
    if roles:
        assert pdp_allows(who, "view", cases) == shown
    else:
        assert_refused(who, "view", cases)
        assert shown == set()


@each_principal
@each_role_set
def test_case_creation_matches_row_security(
    database: DatabaseSettings, oid: uuid.UUID, roles: tuple[Role, ...]
) -> None:
    who = Principal(oid=oid, roles=frozenset(roles))
    preparers = {"own": oid, "someone-else's": SOMEONE_ELSE}
    new_cases = [
        case_for(name, preparer, "intake") for name, preparer in preparers.items()
    ]
    with acting_as(database, oid, *roles) as connection:
        created = {
            name
            for name, preparer in preparers.items()
            if creates(connection, preparer)
        }
    if roles:
        assert pdp_allows(who, "create", new_cases) == created
    else:
        assert_refused(who, "create", new_cases)
        assert created == set()


@each_labelled_role_set
def test_allowed_labels_per_role_set(
    roles: tuple[Role, ...], expected: set[str]
) -> None:
    assert labels_for(Principal(oid=PREPARER, roles=frozenset(roles))) == expected


@pytest.mark.usefixtures("both_labels_loaded")
@each_labelled_role_set
def test_tier_labels_per_role_set(
    database: DatabaseSettings, roles: tuple[Role, ...], expected: set[str]
) -> None:
    tier = tier_for(labels_for(Principal(oid=PREPARER, roles=frozenset(roles))))
    with connect(database, options=f"-c role={tier}") as connection:
        shown = {
            label
            for (label,) in connection.execute(
                "SELECT DISTINCT access_label FROM corpus.chunks"
            )
        }
    assert shown == expected


def test_the_label_batch_covers_every_label(superuser: DatabaseSettings) -> None:
    with connect(superuser) as connection:
        labels = {
            label
            for (label,) in connection.execute("SELECT label FROM corpus.access_labels")
        }
    assert set(ACCESS_LABELS) == labels

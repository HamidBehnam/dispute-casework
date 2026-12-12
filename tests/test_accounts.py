import asyncio
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import MagicMock

import accounts
import pytest
from accounts import AccountSettings, main, run
from psycopg.conninfo import make_conninfo
from pydantic import ValidationError

from dispute_casework.database import DatabaseSettings, connect

SETTINGS = AccountSettings(identity_tenant_id="identity", api_client_id="api-client")
PREPARER, APPROVER, VIEWER, FORMER = (uuid.uuid4() for _ in range(4))


def user(oid: uuid.UUID | None, principal_type: str = "User") -> SimpleNamespace:
    return SimpleNamespace(principal_id=oid, principal_type=principal_type)


class FakeGraph:
    """The API service principal's app-role assignments, served as numbered pages.

    A page is a list of assignments, or an answer served as it is; every list but
    the last page carries a nextLink to the page after it.
    """

    def __init__(self, *pages: list[SimpleNamespace] | SimpleNamespace | None) -> None:
        self.pages = pages
        self.principal: SimpleNamespace | None = SimpleNamespace(id="api-principal")
        self.asked_for: str | None = None
        self.service_principals = SimpleNamespace(
            by_service_principal_id=self.by_service_principal_id
        )

    def service_principals_with_app_id(self, app_id: str) -> SimpleNamespace:
        assert app_id == SETTINGS.api_client_id

        async def get() -> SimpleNamespace | None:
            return self.principal

        return SimpleNamespace(get=get)

    def by_service_principal_id(self, principal_id: str) -> SimpleNamespace:
        self.asked_for = principal_id
        return SimpleNamespace(
            app_role_assigned_to=SimpleNamespace(
                get=lambda: self.page(0), with_url=self.with_url
            )
        )

    def with_url(self, url: str) -> SimpleNamespace:
        return SimpleNamespace(get=lambda: self.page(int(url.removeprefix("next-"))))

    async def page(self, number: int) -> SimpleNamespace | None:
        value = self.pages[number]
        if not isinstance(value, list):
            return value
        last = number == len(self.pages) - 1
        return SimpleNamespace(
            value=value, odata_next_link=None if last else f"next-{number + 1}"
        )


@pytest.fixture(autouse=True)
def empty_allow_list(superuser: DatabaseSettings) -> Iterator[None]:
    yield
    with connect(superuser) as connection:
        connection.execute("TRUNCATE app.allowed_users")


@pytest.fixture
def member(superuser: DatabaseSettings) -> Iterator[DatabaseSettings]:
    """A login that can set app_owner and has none of its rights until it does."""
    login = "dcw_member"
    with connect(superuser) as connection:
        connection.execute(f"DROP ROLE IF EXISTS {login}")
        connection.execute(f"CREATE ROLE {login} LOGIN PASSWORD '{login}'")
        connection.execute(f"GRANT app_owner TO {login} WITH INHERIT FALSE")
    url = superuser.url.get_secret_value()
    yield DatabaseSettings(url=make_conninfo(url, user=login, password=login))
    with connect(superuser) as connection:
        connection.execute(f"DROP ROLE {login}")


def listing(superuser: DatabaseSettings, *oids: uuid.UUID) -> None:
    with connect(superuser) as connection:
        connection.cursor().executemany(
            "INSERT INTO app.allowed_users (oid) VALUES (%s)", [(oid,) for oid in oids]
        )


def listed(superuser: DatabaseSettings) -> set[uuid.UUID]:
    with connect(superuser) as connection:
        rows = connection.execute("SELECT oid FROM app.allowed_users").fetchall()
    return {oid for (oid,) in rows}


def apply(graph: FakeGraph, runner: DatabaseSettings, command: str = "apply") -> None:
    asyncio.run(run(command, graph, runner, SETTINGS))  # type: ignore[arg-type]


def test_apply_adds_only_missing_users(
    runner: DatabaseSettings,
    superuser: DatabaseSettings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    listing(superuser, PREPARER)
    apply(FakeGraph([user(PREPARER), user(APPROVER), user(VIEWER)]), runner)
    assert listed(superuser) == {PREPARER, APPROVER, VIEWER}
    assert capsys.readouterr().out.splitlines() == [
        "3 assigned users",
        "2 added, 0 removed",
    ]


def test_apply_removes_unassigned_users(
    runner: DatabaseSettings,
    superuser: DatabaseSettings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    listing(superuser, PREPARER, FORMER)
    apply(FakeGraph([user(PREPARER)]), runner)
    assert listed(superuser) == {PREPARER}
    assert capsys.readouterr().out.splitlines() == [
        "1 assigned users",
        "0 added, 1 removed",
    ]


def test_second_apply_changes_nothing(
    runner: DatabaseSettings,
    superuser: DatabaseSettings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    graph = FakeGraph([user(PREPARER), user(APPROVER)])
    apply(graph, runner)
    capsys.readouterr()
    apply(graph, runner)
    assert listed(superuser) == {PREPARER, APPROVER}
    assert capsys.readouterr().out.splitlines() == [
        "2 assigned users",
        "0 added, 0 removed",
    ]


def test_plan_changes_nothing(
    runner: DatabaseSettings,
    superuser: DatabaseSettings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    listing(superuser, FORMER)
    apply(FakeGraph([user(PREPARER), user(APPROVER)]), runner, command="plan")
    assert listed(superuser) == {FORMER}
    assert capsys.readouterr().out.splitlines() == [
        "2 assigned users",
        "2 to add, 1 to remove",
    ]


def test_the_assignments_asked_for_are_the_service_principals(
    runner: DatabaseSettings,
) -> None:
    graph = FakeGraph([user(PREPARER)])
    apply(graph, runner)
    assert graph.asked_for == "api-principal"


@pytest.mark.parametrize(
    "principal", [None, SimpleNamespace(id=None)], ids=["missing", "without an id"]
)
def test_an_incomplete_service_principal_changes_nothing(
    runner: DatabaseSettings,
    superuser: DatabaseSettings,
    principal: SimpleNamespace | None,
) -> None:
    listing(superuser, VIEWER)
    graph = FakeGraph([user(PREPARER)])
    graph.principal = principal
    with pytest.raises(Exception, match="service principal without an id") as stop:
        apply(graph, runner)
    assert stop.type is RuntimeError
    assert listed(superuser) == {VIEWER}


@pytest.mark.parametrize(
    "answer",
    [None, SimpleNamespace(value=None, odata_next_link=None)],
    ids=["missing", "without a value"],
)
def test_an_incomplete_answer_changes_nothing(
    runner: DatabaseSettings,
    superuser: DatabaseSettings,
    answer: SimpleNamespace | None,
) -> None:
    listing(superuser, VIEWER)
    with pytest.raises(Exception, match="no app-role assignment page") as stop:
        apply(FakeGraph([user(PREPARER)], answer, [user(VIEWER)]), runner)
    assert stop.type is RuntimeError
    assert listed(superuser) == {VIEWER}


@pytest.mark.parametrize("command", ["plan", "apply"])
def test_an_answer_without_a_user_changes_nothing(
    runner: DatabaseSettings, superuser: DatabaseSettings, command: str
) -> None:
    listing(superuser, VIEWER)
    with pytest.raises(RuntimeError, match="^Graph returned no assigned user$"):
        apply(FakeGraph([], []), runner, command)
    assert listed(superuser) == {VIEWER}


def test_an_empty_page_with_a_next_link_is_followed(
    runner: DatabaseSettings, superuser: DatabaseSettings
) -> None:
    listing(superuser, VIEWER)
    apply(FakeGraph([user(PREPARER)], [], [user(VIEWER)]), runner)
    assert listed(superuser) == {PREPARER, VIEWER}


def test_a_non_user_assignment_changes_nothing(
    runner: DatabaseSettings, superuser: DatabaseSettings
) -> None:
    listing(superuser, FORMER)
    with pytest.raises(RuntimeError, match="not a user's"):
        apply(FakeGraph([user(PREPARER), user(uuid.uuid4(), "Group")]), runner)
    assert listed(superuser) == {FORMER}


def test_an_assignment_without_a_principal_id_changes_nothing(
    runner: DatabaseSettings, superuser: DatabaseSettings
) -> None:
    listing(superuser, FORMER)
    with pytest.raises(RuntimeError, match="with no principal id"):
        apply(FakeGraph([user(PREPARER), user(None)]), runner)
    assert listed(superuser) == {FORMER}


def test_a_user_with_two_roles_is_listed_once(
    runner: DatabaseSettings, superuser: DatabaseSettings
) -> None:
    apply(FakeGraph([user(PREPARER), user(APPROVER)], [user(APPROVER)]), runner)
    assert listed(superuser) == {PREPARER, APPROVER}


def test_the_list_is_changed_as_app_owner(
    member: DatabaseSettings, superuser: DatabaseSettings
) -> None:
    apply(FakeGraph([user(PREPARER)]), member)
    assert listed(superuser) == {PREPARER}


def test_main_plans_and_applies_in_the_identity_tenant(
    runner: DatabaseSettings,
    superuser: DatabaseSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    credential = MagicMock()
    graph = FakeGraph([user(PREPARER)])
    monkeypatch.setattr(accounts, "AzureCliCredential", credential)
    monkeypatch.setattr(accounts, "GraphServiceClient", MagicMock(return_value=graph))
    monkeypatch.setenv("IDENTITY_TENANT_ID", SETTINGS.identity_tenant_id)
    monkeypatch.setenv("API_CLIENT_ID", SETTINGS.api_client_id)
    monkeypatch.setenv("DATABASE_URL", runner.url.get_secret_value())
    listing(superuser, FORMER)
    asyncio.run(main("plan"))
    assert listed(superuser) == {FORMER}
    asyncio.run(main("apply"))
    assert listed(superuser) == {PREPARER}
    credential.assert_called_with(tenant_id=SETTINGS.identity_tenant_id)


def test_a_missing_variable_does_not_print_the_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IDENTITY_TENANT_ID", "identity-tenant")
    monkeypatch.delenv("API_CLIENT_ID", raising=False)
    with pytest.raises(ValidationError) as error:
        AccountSettings()
    assert "identity-tenant" not in str(error.value)

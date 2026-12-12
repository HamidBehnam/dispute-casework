import asyncio
import uuid
from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from accounts import AccountSettings, run

from dispute_casework.database import DatabaseSettings, connect

SETTINGS = AccountSettings(identity_tenant_id="identity", api_client_id="api-client")
PREPARER, APPROVER, VIEWER, FORMER = (uuid.uuid4() for _ in range(4))
UNASSIGNED_MEMBER = uuid.uuid4()


def user(oid: uuid.UUID | None, principal_type: str = "User") -> SimpleNamespace:
    return SimpleNamespace(principal_id=oid, principal_type=principal_type)


class FakeGraph:
    """The API service principal's app-role assignments, served as numbered pages.

    A page is a list of assignments or None for a missing answer; every page but
    the last carries a nextLink to the one after it.
    """

    def __init__(self, *pages: list[SimpleNamespace] | None) -> None:
        self.pages = pages
        self.service_principals = SimpleNamespace(
            by_service_principal_id=lambda _: SimpleNamespace(
                app_role_assigned_to=SimpleNamespace(
                    get=lambda: self.page(0), with_url=self.with_url
                )
            )
        )

    def service_principals_with_app_id(self, app_id: str) -> SimpleNamespace:
        assert app_id == SETTINGS.api_client_id

        async def get() -> SimpleNamespace:
            return SimpleNamespace(id="api-principal")

        return SimpleNamespace(get=get)

    def with_url(self, url: str) -> SimpleNamespace:
        return SimpleNamespace(get=lambda: self.page(int(url.removeprefix("next-"))))

    async def page(self, number: int) -> SimpleNamespace | None:
        value = self.pages[number]
        if value is None:
            return None
        last = number == len(self.pages) - 1
        return SimpleNamespace(
            value=value, odata_next_link=None if last else f"next-{number + 1}"
        )


@pytest.fixture(autouse=True)
def empty_allow_list(superuser: DatabaseSettings) -> Iterator[None]:
    yield
    with connect(superuser) as connection:
        connection.execute("TRUNCATE app.allowed_users")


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
    assert capsys.readouterr().out.splitlines()[-1] == "2 to add, 0 to remove"


def test_apply_removes_unassigned_users(
    runner: DatabaseSettings,
    superuser: DatabaseSettings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    listing(superuser, PREPARER, FORMER)
    apply(FakeGraph([user(PREPARER)]), runner)
    assert listed(superuser) == {PREPARER}
    assert capsys.readouterr().out.splitlines()[-1] == "0 to add, 1 to remove"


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
    assert capsys.readouterr().out.splitlines()[-1] == "0 to add, 0 to remove"


def test_plan_changes_nothing(
    runner: DatabaseSettings,
    superuser: DatabaseSettings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    listing(superuser, FORMER)
    apply(FakeGraph([user(PREPARER)]), runner, command="plan")
    assert listed(superuser) == {FORMER}
    assert capsys.readouterr().out.splitlines()[-1] == "1 to add, 1 to remove"


def test_unassigned_member_is_not_added(
    runner: DatabaseSettings, superuser: DatabaseSettings
) -> None:
    apply(FakeGraph([user(PREPARER), user(APPROVER)]), runner)
    assert UNASSIGNED_MEMBER not in listed(superuser)
    assert listed(superuser) == {PREPARER, APPROVER}


def test_an_incomplete_answer_changes_nothing(
    runner: DatabaseSettings, superuser: DatabaseSettings
) -> None:
    listing(superuser, VIEWER)
    with pytest.raises(RuntimeError, match="no app-role assignment page"):
        apply(FakeGraph([user(PREPARER)], None, [user(VIEWER)]), runner)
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

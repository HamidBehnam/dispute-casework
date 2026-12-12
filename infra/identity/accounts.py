"""The allow-list: app.allowed_users holds exactly the users assigned an app role
on the API.

    uv run python infra/identity/accounts.py plan
    uv run python infra/identity/accounts.py apply

Run after revision 0007, which creates the table, and after personas.py, with
IDENTITY_TENANT_ID and API_CLIENT_ID as for it and DATABASE_URL naming a login that
holds app_owner (the migration runner). Nobody is on the list until the first apply.

Every page of assignments is read before the database is touched, and an answer
that holds no user stops plan and apply alike, so the list is never emptied. It
changes in one MERGE: apply commits it, plan rolls it back. A run that succeeds
prints counts only, and a second apply changes nothing.
"""

import argparse
import asyncio
from collections import Counter
from uuid import UUID

from azure.identity.aio import AzureCliCredential
from msgraph.graph_service_client import GraphServiceClient
from pydantic_settings import BaseSettings, SettingsConfigDict

from dispute_casework.database import DatabaseSettings, connect

GRAPH_SCOPES = ["https://graph.microsoft.com/.default"]


class AccountSettings(BaseSettings):
    model_config = SettingsConfigDict(hide_input_in_errors=True)

    identity_tenant_id: str
    api_client_id: str


async def assigned_users(graph: GraphServiceClient, api_client_id: str) -> set[UUID]:
    principal = await graph.service_principals_with_app_id(api_client_id).get()
    if not (principal and principal.id):
        raise RuntimeError("Graph returned the api service principal without an id")
    assignments = graph.service_principals.by_service_principal_id(
        principal.id
    ).app_role_assigned_to
    users = set()
    page = await assignments.get()
    while True:
        if not (page and page.value is not None):
            raise RuntimeError("Graph returned no app-role assignment page")
        for assignment in page.value:
            if assignment.principal_type != "User":
                raise RuntimeError("Graph returned an assignment that is not a user's")
            if not assignment.principal_id:
                raise RuntimeError("Graph returned an assignment with no principal id")
            users.add(assignment.principal_id)
        # An empty page can still carry a nextLink; only its absence ends the read.
        if not page.odata_next_link:
            return users
        page = await assignments.with_url(page.odata_next_link).get()


def merge(database: DatabaseSettings, users: set[UUID], commit: bool) -> Counter[str]:
    with connect(database, options="-c role=app_owner") as connection:
        actions = connection.execute(
            "MERGE INTO app.allowed_users AS listed"
            " USING (SELECT unnest(%s::uuid[]) AS oid) AS assigned"
            " ON listed.oid = assigned.oid"
            " WHEN NOT MATCHED THEN INSERT (oid) VALUES (assigned.oid)"
            " WHEN NOT MATCHED BY SOURCE THEN DELETE"
            " RETURNING merge_action()",
            (list(users),),
        ).fetchall()
        if not commit:
            connection.rollback()
    return Counter(action for (action,) in actions)


async def run(
    command: str,
    graph: GraphServiceClient,
    database: DatabaseSettings,
    settings: AccountSettings,
) -> None:
    users = await assigned_users(graph, settings.api_client_id)
    if not users:
        raise RuntimeError("Graph returned no assigned user")
    counts = merge(database, users, commit=command == "apply")
    print(f"{len(users)} assigned users")
    if command == "apply":
        print(f"{counts['INSERT']} added, {counts['DELETE']} removed")
    else:
        print(f"{counts['INSERT']} to add, {counts['DELETE']} to remove")


async def main(command: str) -> None:
    settings = AccountSettings()
    async with AzureCliCredential(tenant_id=settings.identity_tenant_id) as credential:
        graph = GraphServiceClient(credential, scopes=GRAPH_SCOPES)
        await run(command, graph, DatabaseSettings(), settings)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["plan", "apply"])
    asyncio.run(main(parser.parse_args().command))

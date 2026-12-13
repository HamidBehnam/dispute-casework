# ADR 0015: Authorization by Cerbos policies and an allow-list

Status: Accepted. Supersedes 0007 and 0010 in part:
- 0007, the "One Container App with four containers" bullet's "Cerbos 0.55.0 pinned by digest with strict evaluation and schema rejection over an empty policies directory" (`infra/app` now pins 0.58.0 and fills the directory from the backend image);
- 0010, the "principal comes from two transaction-scoped settings" bullet's "so no row is visible" (with `app.oid` set and `app.roles` missing, `app_rw` still sees the principal's own allow-list row);
- 0010, the visibility table's three rows, "the cases they prepared", "cases in `awaiting_approval`, … that they did not prepare" and "every case" (each now holds only for a principal on the allow-list);
- 0010, the "What each role may insert" bullet's "only a preparer, naming themself as its preparer" (the preparer is also on the allow-list, for an action too), "of an action they can see" and "on a case they can see" (sight alone no longer suffices: the writing role's own reach decides);
- 0010, the "Grants" bullet's "SELECT on the four tables" (`app_rw` also reads `app.allowed_users`).

## Context

The backend verifies a token and reads its roles (ADR 0008), and row security decides which rows a principal reaches (ADR 0005, ADR 0010). Neither decides whether an approver may execute an approved case, whether a tool may be called in it, or whether writes are switched off. The design gives those decisions to one policy engine, asked for every case action, tool call and access label, with row security underneath. ADR 0010 left two points to this step: whether "assigned" enters the visibility matrix, and the wider write reach of a principal who holds restricted viewer together with a writing role.

## Decision

- **The engine is Cerbos 0.58.0, pinned by digest, as a sidecar of the backend, which asks it over gRPC on 127.0.0.1:3593.** The call is not encrypted; it stays inside the replica, one trust boundary in ADR 0007. These settings are the same in `compose.yaml` and in `infra/app`, and a test compares them:
  - strict evaluation: a rule whose condition errors denies its actions instead of being skipped;
  - schema rejection: a request with an unknown, missing or mistyped attribute is denied;
  - every decision is logged to the container's standard output;
  - telemetry is off.
- **Two resource policies, in `src/dispute_casework/policies/`,** so they ship in the package with the code that asks. The principal is the token's object ID and roles, with no attribute.
  - `case` takes three attributes, `preparer`, `status` and `writes_enabled`. A tool call is an action on the case it runs in:

    | Role | Allowed | When |
    |---|---|---|
    | Preparer | `view`, `create`, `run`, `edit`, `submit`, `call:account_activity`, `call:deadlines`, `call:citation_lookup` | they prepared the case |
    | Approver | `view` | they did not prepare it, and it is in `awaiting_approval` or a later status |
    | Approver | `return`, `reject` | they did not prepare it, and it is in `awaiting_approval` |
    | Approver | `approve` | as for `return`, and `writes_enabled` is true |
    | Approver | `execute`, `call:post_action` | they did not prepare it, it is `approved`, and `writes_enabled` is true |
    | Restricted viewer | `view` | always |

  - `access_label` has one action, `read`: preparers and approvers read `public` and `restricted`, a restricted viewer `public` only. An approver checks findings that cite the restricted procedures, so they read what the preparer read.
- **Ownership is the preparer.** "Assigned" is not part of the model, in the policies or in row security, and no case records an assignee; this answers ADR 0010.
- **Roles add up.** No rule needs two roles and none denies, so a principal may do what any of its roles allows, and a second role takes nothing away. Each write needs the writing role's own reach: a restricted viewer's sight of every case widens no write.
- **The kill switch is the attribute `writes_enabled`.** When it is false, `approve`, `execute` and `call:post_action` are denied, and the denial is in the decision log. `return` and `reject` stay open, because they send the case back to a person. The caller reads the switch and passes it in.
- **The seam is three functions in `dispute_casework.authz`,** which nothing in the application calls at this step.
  - `authorize` asks one action on one case and returns the decision. The caller builds the case from the database row and the switch, never from the request.
  - `allowed_labels` asks both labels in one request. `tier_for` turns the answer into the database role that shows exactly those labels, and raises `PermissionError` for any other set, the empty one included.
  - A request without a decision raises and is never read as one: `INVALID_ARGUMENT` for a principal with no role, `UNAVAILABLE` at once for a policy engine that is down, `DEADLINE_EXCEEDED` after 5 seconds for one that does not answer.
- **The backend does not start until the running engine passes the policy tests.** At start-up it asks the engine every question of the package's seven suites, 300 in all, and expects a denial wherever a test lists no outcome.
  - The check has 120 seconds, the wait for an engine that is still starting included. The startup probe allows 240 tries a second apart, so the backend's own refusal comes first.
  - It refuses to start on any answer that differs, on no answer within the limit, on a suite that sets a field the replay does not honour, on a test above the engine's default limit of 50 resources or 50 actions, and when there is no test. uvicorn then exits before it opens its port.
  - The probes of ADR 0007 are unchanged, and no route is added.
- **The allow-list is `app.allowed_users`, enforced by row security (revision 0007).**
  - The policies that read and create cases require the principal to be on it. The policies on actions, approvals and audit events read the case under those, so a principal off the list sees no case, action, approval or audit event and writes none.
  - The table's row security is enabled and not forced: `app_rw` reads its principal's own row and writes nothing, no role the login can set writes it, and its owner `app_owner` does.
- **Revision 0007 also gives each write its role's own reach.** An approval needs its action's case in `awaiting_approval` or a later status. An audit event needs a preparer on their own case, or an approver on a case in those statuses that they did not prepare.
- **`infra/identity/accounts.py` fills the list** with exactly the users assigned an app role on the API.
  - It reads every page from Microsoft Graph before it touches the database, then changes the list in one `MERGE` as `app_owner`. `plan` rolls it back and `apply` commits it; both print counts only.
  - It stops before any change when the service principal has no ID, a page is missing, an assignment is not a user's or has no principal ID, or no user is assigned.
- **A parity test compares the engine with row security** for every set of one or more of the three roles, with principals on the allow-list: the cases a principal views and creates, and the labels it reads against those its tier shows. For a principal with no role it checks that the engine refuses the question about a case and that row security shows and admits none.
- **`.github/workflows/ci.yml` has three policy steps:** compile the policies and run their tests under strict evaluation, do the same for the fixture engine's policies, and require the compiler to refuse a pair of policies that share a scope and set different `scopePermissions`.
- **In `infra/app` the policies come from the backend image.** An init container copies the policies and schemas, without the tests, into the volume Cerbos reads. The engine there is set not to watch its files, unlike the local one, so that it serves what it loaded until it restarts.
- **The database is applied, the containers are not.** Revision 0007 and the first apply of the allow-list were run on psql-dcw-cus on Dec 13, 2026, as the administrators group: 6 users were added and a second plan changed nothing. A read-only catalog comparison with the local database matched; the differences are the creator grant-back rows (ADR 0010) and the login that holds `dcw_service`. `infra/app` is applied at step 18.
- **Rows of `INVARIANTS.md` that revision 0007 restates,** recorded here because an item leaves that list only through an ADR:
  - forced row security: `app.allowed_users` has row security that is not forced;
  - `app_rw`'s privileges: they include `SELECT` on `app.allowed_users`;
  - a connection with a setting missing: without `app.roles` it can still see the principal's own allow-list row, so the row names the four case tables;
  - the cases an approver sees, and an action's insert: the principal is on the allow-list;
  - an approval and an audit event: the principal is on the allow-list, and each needs the writing role's own reach, not sight of the case alone.

## What it does

A question about a case, a tool call or a label gets one answer from one set of reviewed rules, and a question that cannot be answered is an error, not a permission. Under these rules an approver never decides or executes a case they prepared, one switch denies approval, execution and the post to the bank, and a restricted viewer may read the label `public` only. The database shows no case to a person who is not on the list, even when the application asks for one.

## What it changed and what it costs

**What it changed.** The backend needs a running policy engine to start, and Compose runs two: one with the package's policies and one with the tests' own fixtures. At this step the start-up check is the only code that asks the engine: no route does, `retrieve` takes a store it is given and asks nobody, and nothing stores the kill switch. The callers come with the MCP server, the agent and the approval route.

**What it costs:**
- **Four direct runtime dependencies:** `cerbos`, `grpcio`, `protobuf` and `pyyaml`. With what they bring, the image gains sixteen packages, `grpcio-tools` among them.
- **A network call for every decision,** and no decision while the engine is down.
- **The start-up check runs once and does not see every setting.** An engine that restarts later loads its policies again and is not asked again. With strict evaluation off, every answer to the policy tests stays the same; the test that compares the settings and one that asks the fixture engine hold that setting.
- **A removed preparer leaves their cases behind.** When a preparer is taken off the list, a restricted viewer can read their cases that have not reached approval, and nobody can work them. A later step adds reassignment.
- **The allow-list covers the case tables only.** Cerbos, the sign-in, the corpus tiers and the mock bank's role do not read it. It changes only when the script is run, so a user unassigned in Entra stays on it until then. It trusts the principal the session sets, as every app policy does (ADR 0010).
- **`authorize` returns yes or no.** A denial by a rule and one by a schema look the same to the caller, and the engine's call ID, which the decision log carries, is not returned.
- **Some status rules are in Cerbos alone.** Row security admits an approval in any status from `awaiting_approval` on, where Cerbos admits that one only; ADR 0010 leaves the database's check to step 15. The preparer's rules read no status at all.

**Not shown yet:** an image built for amd64, the start-up check against an engine on Azure, the init container's delivery and its cost, and the engine on Azure with file watching off. Until step 18 applies `infra/app`, the deployed container runs what ADR 0007 describes.

## Why it over the alternatives

- **A policy engine over checks in the application's code.** The rules are files of their own, tested without the application; every decision is logged in one place; and the backend and the later MCP server ask the same rules.
- **Cerbos over OPA, OpenFGA and Cedar.** The rules here compare a role with a case's attributes, which Cerbos states in YAML with conditions in CEL, with request schemas and a test runner in the same binary. OPA is the main alternative and would do the job; its policies are written wholly in Rego, a language of its own. OpenFGA is built around relationships, and these rules need one, the preparer. Cedar's partial evaluation, weighed for filtering data by policy, is experimental. Cerbos's query plans counted in its favour for the same use; this step does not need them, as the labels below show.
- **0.58.0 over 0.55.0.** 0.55.0 compiles two policies with conflicting `scopePermissions` in one scope; 0.56.0 fixed that, and 0.58.0 was the latest release when the pin moved. No policy of the package has a scope, so the refusal and the CI step that requires it guard a later one.
- **The gRPC client over the HTTP client,** which the vendor keeps for backwards compatibility; it tells new projects to use gRPC.
- **Labels and a tier over query-plan filters.** A tier's connection already shows exactly its own labels through row security (ADR 0005), so the allowed labels only have to pick the tier; a filter built from the policy would be a second copy of that rule.
- **A check at start-up over a probe route that replays the tests.** A probe would ask 300 questions at every interval, and it would have to carry the origin header, which ADR 0007 keeps out of every probe.
- **The vendor's answers over a comparison of files.** The start-up check asks the engine that will decide, so it also catches a policy that was not delivered or schema rejection switched off.
- **An allow-list over Entra's assignment alone.** Entra refuses a token to a member assigned no role (ADR 0008), but a token already issued is accepted until it expires, and for the 300 seconds of clock skew after that. The list refuses in the database, on every read and write of a case, from the script's next `apply`.
- **The allow-list in row security over an attribute in Cerbos.** The database refuses even when the application forgets to ask, and the backend needs no extra read before each question.
- **Not forced over forced.** The table's one writer is its owner, which no application connection can set; forcing would need a policy that admits the owner to every row, with the same result.
- **Roles that add up over a restricted viewer that forbids writes.** A role then means the same whatever it is held with, and no rule takes away what another role allows.
- **An init container over a second image or a remote store.** One digest carries the policies, their tests and the code that checks them; a Cerbos image of the project's own is one more to build and pin, and git or blob storage is one more service and credential.

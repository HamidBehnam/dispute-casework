# ADR 0012: The mock bank and its verified write

Status: Accepted. Supersedes 0010 in part:
- the "Revision 0004" bullet's "The ledger has no policy and no grant to any role the application can set." (revision 0006 gives `bank_rw` grants and two policies on the ledger);
- the "principal comes from two transaction-scoped settings" bullet's "The policies read them as …" and "… so no row is visible and no insert passes." (`bank_rw`'s policies on `app.actions` and `app.approvals` read no setting, so with none it sees every approved action and approval);
- "One permissive policy per command, SELECT and INSERT, on each app table." (`app.actions` and `app.approvals` now carry a second SELECT policy, for `bank_rw`).

## Context

An approved provisional credit has to post to the customer's account exactly once, and only as the approver approved it. Evals and CI need that bank to be deterministic and offline, so the design replaces a hosted issuer sandbox with a small service of the project's own, shaped like a recognized issuer's disputes API. The bank also holds the dates the deadline tool computes from: when a statement was sent, when a notice was received, the first deposit, the posting date.

## Decision

- **The issuer shape is Lithic's API at version 2026-07-01, as docs.lithic.com serves it.**
  - Lithic selects a version by the `api-version` request header and serves 2024-01-15 to a request without one (docs.lithic.com/docs/api-versioning).
  - `dispute_casework.mockbank:create_app` serves five routes, a subset of Lithic's:
    - `GET /v1/financial_accounts/{financial_account_token}`, its `/statements`;
    - `GET /v1/account_activity`;
    - `GET /v2/disputes/{dispute_token}`;
    - `POST /v1/management_operations`.
  - A dispute carries Lithic's `transaction.token`, and `amounts.cardholder.provisional`, summed from the ledger.
  - `notice_received_on` is the bank's own extension field, a date in place of Lithic's `opened`: every period of 1005.11(c) runs from the institution's receipt of the notice.
  - Lithic's spec repository and SDK main carry a provisional credit only as a `CARDHOLDER_LIABILITY` event with action `PROVISIONAL_CREDIT_GRANTED`. Which API version they describe is not established.
  - Statements carry `statement_start_date`, `statement_end_date` and `sent_on` for every account kind. Lithic's statements are credit statements, and Regulation E's 60-day window runs from when the institution sends the statement.
  - There is no pagination envelope.
  - Each answer carries only the fields a named consumer reads, so a dispute does not carry every field Lithic's dispute has, and an account's `kind`, `holder_name` and `opened_on` are the bank's own fields.
  - The request has no `effective_date`, and the bank answers 400 to a body that carries one. The bank sets the posting date itself: its New York calendar date, in the column default `(now() AT TIME ZONE 'America/New_York')::date`, whatever the session's time zone.
- **The answer to a post is Lithic's `management_operation_transaction`.**
  - It carries the 14 fields Lithic's schema requires once its `allOf` and `$ref` are resolved, `events` among them, and the optional `external_resource`. Lithic's schema gives several of them a type only, so the bank states their values and takes each value from Lithic's own definition of the same field elsewhere:
    - `currency` is "USD". The `currency` component reads "3-character alphabetic ISO 4217 currency", example "USD", and the bank's amounts are US-dollar cents.
    - `status` is `SETTLED`, `settled_amount` the entry's amount and `pending_amount` 0. A provisional credit posts in one transaction and has no pending phase. `book-transfer-transaction` defines `pending_amount` as going "to zero over time once the financial transaction is settled", and the examples on `book-transfer-transaction-created` and `payment-transaction` are `SETTLED` with `pending_amount` 0.
    - `transaction_series` is null, which its `oneOf` allows; the bank groups no transactions.
  - The one event:
    - its `memo` is "PROVISIONAL CREDIT", the descriptor the activity route gives a ledger entry;
    - its `token` is `uuid5` of the operation's token under a fixed namespace, so it is distinct from the operation's token, the same on every replay, and needs no column. Lithic's sibling events define their token as "Globally unique identifier."
  - `external_resource` names the dispute.
- **The write runs in one transaction, committed before the answer is sent.**
  - The transaction dependency is declared with FastAPI's `scope="function"`, which ends it before the response goes out, so a failed commit answers 500, never 200.
  - In order, the write:
    - takes a transaction-level advisory lock on the token's first eight bytes (`pg_advisory_xact_lock`), released at the commit, so posts of one token run one after another;
    - reads the approved action's dispute;
    - reads any ledger entry already under the token;
    - otherwise inserts `ON CONFLICT DO NOTHING` as `bank_rw`, which with no conflict target absorbs a conflict with any unique index;
    - when the insert returns no row, reads the token's entry again, since a statement that took no token lock may have posted it;
    - compares the entry with the request.
  - A post that races another of its token is therefore answered as if it came second, which is the first of the two answers Lithic documents for concurrent requests: "as if the requests happened sequentially".
  - The insert passes only under the ledger's policy: an approved action whose ID is the token, and whose payload contains the posted kind, account, dispute and amount.
  - Answers:
    - **404** when no approved action carries the token, or the policy or a key refuses the post. That includes an approved payload the bank cannot post: a null, missing or malformed dispute, read with `pg_input_is_valid` so no error is raised, or a dispute on another account.
    - **400** for a malformed body, and for a second provisional credit on one dispute: the insert returns no row and the token still has no entry, so the conflict was another action's credit on that dispute.
    - **422** for a replay of a posted token with another account or amount, racing the first post or after it, Lithic's documented answer to a repeated idempotency key with a modified body (docs.lithic.com/docs/idempotent-requests). Management operations' `token` is a body field, not Lithic's `Idempotency-Key` header.
    - **200** for an identical replay, racing the first post or after it, with the same body as the first post.
  - The 400 answer leaves out each error's `input` and `ctx`.
- **Revision 0006, forward-only on 0005, in one transaction.**
  - It creates `bank.accounts`, `transactions`, `statements` and `disputes`, owned by `bank_owner`, with their CHECKs and a statement date rule (`period_start <= period_end AND sent_on >= period_end`).
  - A dispute's transaction is on its account, by a composite key.
  - On the ledger, it retypes `idempotency_key` to uuid, the action's ID, and adds:
    - `account_id` and `dispute_id`, NOT NULL, under a composite key to the dispute on its account;
    - `event_type` (`CHECK = 'PROVISIONAL_CREDIT'`) and `amount` (`CHECK > 0`);
    - `effective_on` and `created_at`;
    - the partial unique index `one_provisional_credit_per_dispute`.
- **The role `bank_rw`.**
  - NOLOGIN, granted to `dcw_service` `WITH INHERIT FALSE`, bound at connect with `-c role=bank_rw` on a psycopg pool of one to two connections, and returned to it on checkin.
  - It holds:
    - USAGE on `bank` and `app`;
    - SELECT on the five bank tables;
    - INSERT on the ledger's five posted columns;
    - SELECT on `app.actions (action_id, payload)` and `app.approvals (action_id, decision)`.
  - No role the login can set holds UPDATE, DELETE or TRUNCATE on a bank table.
  - Its policies:
    - it sees an approval only with `decision = 'approve'`, and an action only when it carries such an approval;
    - `ledger_select` lets it read the ledger, which the reads by token and the insert's `RETURNING` need.
  - The ledger has row security enabled and forced. The four record tables have none: one role reads them all, and who may ask is to be decided by the MCP server's policy check before the bank is called, from step 12.
- **The pool budget counts every process.** `check_pool_budget` sums 12 for the backend, 2 for the bank and 2 for a corpus load, which signs in as the same login. That is 16 against the login's `CONNECTION LIMIT` of 16, checked in every pool builder.
- **The seed.**
  - `python -m dispute_casework.bank_build` writes `src/dispute_casework/bank/seed.json` from Faker 40.63.0 (`en_US`, seed 909), pinned exactly in the dev group; the image installs no dependency group.
  - The file holds 14 accounts (11 checking, 3 credit card), 160 statements, 109 transactions and 11 disputes. A test regenerates it and fails when it differs, and it regenerates byte for byte on Linux x86-64.
  - Each dispute is a fixed scenario whose dates were checked against the pinned Part 1005:
    - a notice on day 60 and on day 61 after the statement is sent;
    - a transfer 14 days after the account's opening deposit;
    - ten business days across Saturday 2026-07-04 and across the year end.
  - The foreign, Puerto Rico and new-account disputes are ATM transfers. Comment 11(c)(3)-1 extends the deadlines for debit card transactions, and not for a transaction at an ATM, so a card scenario would mask the state and first-deposit rules.
  - `python -m dispute_casework.bank_seed` loads the file as `bank_owner` in one transaction and refuses a bank that already holds rows.
- **The key.**
  - Every route requires the `Authorization` key, Lithic's scheme, compared with `secrets.compare_digest`. Its declaration on the application means no route is exempt, and the application serves no schema or docs route.
  - The bank does not start on a key shorter than 32 characters, and the rejected value is not written into the error.
  - Only the MCP server and the bank hold the key; it is deployed with them at step 18.
- **On Azure,** revision 0006 and the seed were applied on psql-dcw-cus on Nov 30, 2026, as the administrators group.
  - A read-only catalog comparison with the local database matched in:
    - owners and row-security flags;
    - policies;
    - table, column and schema privileges;
    - constraints and indexes;
    - `bank_rw`'s attributes;
    - `alembic_version`;
    - the row count and the md5 of every bank table.
  - The differences are the creator grant-back rows (ADR 0010) and the login that holds `dcw_service`.

## What it does

An approved provisional credit posts once, with exactly the approved payload, and its answer is sent only after the commit. A replay of the same post, racing it or after it, answers the first entry. A post without an `approve` approval row for its action, or one that differs from the approved payload, writes nothing, refused by the database for any statement sent as `bank_rw`, whatever the bank's code does. The bank serves its records in Lithic's shape to whoever holds the key.

## What it changed and what it costs

**What it changed.**
- The login can set a fifth role, `bank_rw`.
- The app tables gain policies for a second role.
- The ledger gains row security.
- The pool budget counts processes other than the backend.

**What it costs:**
- **The one login reaches the ledger.**
  - Any connection of the login can `SET ROLE app_rw`, set the session's principal and roles (an approver together with a restricted viewer, for one), write an approval, then `SET ROLE bank_rw` and post a credit for it.
  - The ledger policy binds the post to an approval row, not to a verified approver.
  - A second login inside the same Container App would not isolate it, because the containers share their identities (ADR 0010).
  - The bank moves to its own Container App with its own managed identity and database login holding `bank_rw` at step 18, decided on Nov 29, 2026. That removes the main login's `SET ROLE bank_rw`. It does not stop code running in the main replica from writing an approval row through `app_rw`, whose settings are a convention the policies trust (ADR 0010), and having the MCP server, which holds the key, post it.
  - Steps 11 and 15 add the policy engine and the approval route, which bind an approval to a verified user.
- **The owner limit.**
  - The administrators group holds `bank_owner`, so it can turn the ledger's FORCE ROW LEVEL SECURITY off. On Azure it did so inside a transaction that was rolled back.
  - "Tamper-resistant by grants" holds against the application's login, not against the administrators group.
- **No room is left in the budget.** Step 12 must resize a pool or raise the login's limit before it adds the MCP server's pool.
- **Payload containment admits extra keys and a JSON float amount** until steps 14 and 15 type the payload.
- **The record tables carry no row security,** so until the MCP server's policy check at step 12 the key alone limits who reads them.
- **The amount is not capped at the disputed amount.** A credit may include interest (1005.11(c)(2)(i), "including interest where applicable"), so the amount is the approver's.
- **The insert policy checks no action or case status.** Whether it also requires an approved action status is decided with the status changes at step 15.

## Why it over the alternatives

- **A service of the project's own over a hosted issuer sandbox as the system of record.** Evals and CI need a deterministic offline backend, and the sandbox terms are unclear. The design also excludes Apache Fineract, and records no reason for it. Fineract's own documentation describes a core banking system for client data, loan and savings portfolios and accounting, and places the connection to card networks in a surrounding payment hub (fineract.apache.org and fineract.apache.org/docs/current, read Nov 30, 2026).
- **Lithic's shape over Marqeta's `/cases`.** Marqeta's Reg E case is the most specific, but its Reg E guide has no idempotency statement. Lithic's provisional-credit write takes a client token that "will serve as an idempotency token", which is exactly the action ID as idempotency key. The idempotency of no other candidate's provisional-credit write was established.
- **A forced row-security insert policy over a composite foreign key to an approved approval.** A key from the ledger to `app.approvals (action_id, decision)` binds the approval but not the payload, so another account, dispute or amount would post, and it needs `REFERENCES` from `bank_owner` on app columns. The policy binds all four inside the bank's own write transaction, against every role the login can set.
- **One login now over a separate bank login now.** A second login in the same Container App would not isolate the bank, because the containers share their identities. The bank's own app, identity and login come with its deployment at step 18.
- **The start-up budget check over Azure's built-in PgBouncer.** Microsoft Learn: "The PgBouncer feature currently doesn't support the Burstable server compute tier", and the server is Burstable B1ms.
- **A lock on the token over answering 409 to a racing post.** Both are the answers Lithic documents for concurrent requests. The lock is one statement, and it gives the caller the answer it would get by retrying, so it needs no retry.
- **422 over 404 for a modified replay.** 404 would answer a posted token as if no approved action matched. 422 is Lithic's documented answer when a repeated key carries another body.
- **A shared key over an Entra client-credentials token, signed requests, mTLS on localhost or the network alone.** The Main identity is available to every main container, so its token proves the app, not the MCP server. Signatures add signing code for integrity the database already binds. mTLS on localhost holds its certificate where the same identities reach it, and no gain over the key was established. The network alone does not stop the backend.
- **Faker for the seed, generated once and committed.** No generator writes related records from fixed scenarios within fixed date bounds, so the scenarios are the project's own and Faker fills in the rest. A committed file keeps every run on the same records, whatever Faker or Python release is installed.

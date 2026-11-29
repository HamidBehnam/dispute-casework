# ADR 0011: The Regulation E corpus, its content format and the versioned load

Status: Accepted. Supersedes 0004 and 0005 in part.

In 0004:
- the "Database image." bullet's `pgvector/pgvector:0.8.7-pg17` (now `0.8.7-pg18`);
- the "Table." bullet's row IDs `uuid5(snapshot:paragraph_id)` (now `uuid5(<manifest sha256>:<paragraph_id>)`, so two snapshots of one eCFR date never share a row ID).

In 0005:
- the "Server." bullet's "PostgreSQL 17 (18 is a decision for the corpus step)" (the server now runs 18.6);
- the "Who owns the table, who writes, through what." bullet's `TRUNCATE` for `corpus_loader` (the loader now holds `DELETE`);
- the finding "The loader grant inherits."'s "a connection bound to `corpus_loader` truncates and inserts" (the test it names now deletes and inserts);
- the "Corpus reload" entry (a load no longer truncates and refills the table, and no longer labels every row `public`);
- the finding "The load is not atomic: a load that fails midway leaves the table partly filled", and the limit "A load of this corpus against Azure takes minutes, one commit per row over the network, and is not atomic" (the tiers now see only the active snapshot, so a load that stops part way changes nothing they read).

## Context

The agent cites paragraphs, so the corpus has to give every paragraph of Part 1005 a stable ID, a legal status and an access label that the database enforces.

The procedures the bank writes for its staff sit beside the regulation. Some of them are restricted.

ADR 0004 measured the step-2 corpus: one chunk per paragraph, holding its ID, heading path and text ("content format 1"). It left gate d unmet. It fixed the next configuration for this step: settle the label policy, add a context-carrying rule decidable from the source files, embed again as a new configuration, and measure it against the step-2 result, which is kept beside it.

## Decision

### The corpus

**Pin.**
- Part 1005 as the eCFR rendered it on 2023-04-19: the sections, Supplement I and Appendices A and C. Appendix B is reserved and gives no records.
- The pin was checked again by its refresh rule on 2026-11-26. The only amendments after it are 89 FR 106768's, which Public Law 119-10 (May 9, 2025) disapproved, so the pin holds (`corpus_build.PIN_REASON`).

**Records and IDs.**
- Each paragraph is one record. A regulation ID is the eCFR's own node id. A Supplement I ID is rebuilt from the comment numbering, and every number must follow the one before it at its level.
- Appendix A IDs join the appendix id, the form number and the designator. Appendix C records are numbered by their headings.
- `legal_status` is set by source rule: regulation `binding`, Supplement I `official_interpretation`, Appendix A `model_form`, Appendix C `binding`, a procedure `no_legal_force` (`ecfr.LEGAL_STATUS`, `ecfr.APPENDIX_LEGAL_STATUS`).

**Three source defects, each handled by a rule that fires only at its anchor** (`ecfr.LOST_HEADING_AT`, `FUSED_COMMENT_AT`, `PRINTED_TWICE_AT`):
- comments 2 to 7 under 32(b)(1) are printed twice, and the first printing, the text of 85 FR 34870, is kept;
- the 17(b)(3) heading lost its tag;
- two comments under 20(c)(4) are printed as one paragraph.

A number that goes back anywhere else is refused.

**Forms A-9 and A-10(a) to (f).** These forms are listed only in Appendix A's contents. Every source prints their images untitled inside A-8, so they take those images in contents order. The pairing is refused unless the counts match (`ecfr.UNTITLED_IMAGES_IN`).

**Procedures.**
- Ten procedures, one TOML file each, under `corpus/procedures/`.
- The corpus holds the current version of each procedure. A paragraph ID together with its corpus snapshot identifies the text, and `corpus.procedure_versions` keeps the history.
- Each snapshot directory carries copies of the procedure files it was built from.

### Content format 2

**Rule.** A record's embedded, keyword-indexed and reranked string carries:
- the text of its ancestors, outermost first;
- its own text;
- the text of its descendants.

The ancestry is derived from the ID alone (`corpus.chunk_contents`).

**Measurement.** It was measured as pre-registered, paired over the 48 queries of `tests/queries-08.json`, the gates over the 42 of the gate strata (`method.gate_strata`). The three arms are:
- S2, the step-2 files as committed;
- N1, the step-8 corpus in format 1;
- N2, the same corpus in format 2.

**Labels.** A query's label is the lowest paragraph that, read with its own subordinate paragraphs, states the whole answer: a lone list item when its lead-in only introduces it, the lead-in when its condition, deadline, permission or duty is needed. Each label carries the number of the rule it was chosen under (`rule` in `tests/queries-08.json`).

**Who wrote the evaluation set.** A seat that had not seen format 2 wrote the queries and their labels, and the counted run is never re-labelled.

**Results** (in `docs/results/0011-corpus-comparison.json`):

| Pre-registered | Result | Field |
|---|---|---|
| G1, rerank stage | met | `gates.G1_rerank_stage` |
| G2, retrieval stage | met | `gates.G2_retrieval_stage` |
| Shipping decision | format 2 ships; N2 is the default arm | `ships`, `default_arm`, `corpus.DEFAULT_SNAPSHOT_DIR` |
| R1, superiority on the hierarchical stratum | no claim | `reported.R1_hierarchical`, `superiority` false |
| R3, gate d on N2 | rerank lowers recall@5 below the fused top 5: 0.929 against 0.976 | `reported.R3_gate_d_on_N2` |
| Paraphrased stratum | rerank@5 is 0.889 in every arm | `arms.*.strata.paraphrased` |

**The tie report** (`ties`) lists every query as `not_determinable` after rerank, in every arm. So G1 rests on reranked lists whose order under other tie orders is not shown.

**Library versions** are in `method.versions`.

### The load

**A versioned load** (`corpus.load`):
- A snapshot is read only when every file matches its manifest: the XML, HTML, chunks, vectors and procedure files.
- It is inserted beside the active snapshot.
- The loaded counts per source are checked against the manifest.
- The snapshot is made active in one transaction, and the tier policies show only the active snapshot's rows.
- The old snapshot's rows are then removed by `DELETE` through the loader's own policy.
- The loader holds `DELETE` and no `TRUNCATE`, because row security does not filter `TRUNCATE`. This closes the question ADR 0005 and ADR 0010 deferred to this step.

**One load at a time.** A load holds a session advisory lock (`corpus.LOAD_LOCK`) for its whole run, through the insert, the activation and the delete. A second load is refused. The activation runs on the lock's own connection.

**The window that remains.** If the lock's session ends after the activation commits and before the delete, a second load can start, activate, and have its rows removed by the first load's delete. That fails closed: the tiers see no rows, not wrong ones.

**Labels.**
- Regulation, Supplement I and appendix records are `public` by one source-rule map (`ecfr.ACCESS_LABEL`). A source it does not name, or a record carrying another label, refuses the load.
- A procedure record is accepted only as its reviewed file's paragraph, with the file's content, label, procedure ID and version. Each manifest row must equal its file's `version_row()`, so only a YYYY-MM-DD review date holds.
- In the database, a composite key ties each procedure chunk to its version row and label: `(procedure_id, procedure_version, access_label) → procedure_versions`, with a CHECK that a procedure row names its procedure and version and no other row does.

**The review.**
- The ten procedures were reviewed on 2026-11-27 (commit 9d10045), before both step-8 embeds ran.
- A load cannot itself show that a review came before an embed. An embed refuses a procedure whose review date is later than the embed's own UTC date.

### Database

**PostgreSQL 18.**
- Locally: `pgvector/pgvector:0.8.7-pg18` by digest.
- On Azure: `psql-dcw-cus` was upgraded in place from 17.11 to 18.6 on 2026-11-29 UTC. The upgrade cannot be undone.

**Revision 0005 on Azure.**
- 0005 is applied there, and N2 is loaded and active.
- The load took 581 s for 1,862 rows. ADR 0005's 199 s was for 1,742 rows on 17 under revision 0002. The cause of the difference was not measured.
- The grant-back row ADR 0010 recorded is present on 18, and every database reads the libc locale provider (`c`).

**ADR 0010's quotes.** Its PostgreSQL 17 quotations, on table owners and row security and on NULLs in check and foreign-key constraints, are word for word in the PostgreSQL 18 documentation.

**What 0005 adds.**
- `corpus.access_labels`, `corpus.corpus_snapshots` (with one active snapshot) and `corpus.procedure_versions`. Each is under grants only: the tiers read `corpus_snapshots(snapshot_id, active)` and nothing else.
- The key from chunk to snapshot.
- The procedure key and CHECK above.
- The tier policies' active-snapshot clause.

### The exit test and the source documents

**Gate d of ADR 0004** is now one strict expected failure per clause: recall@5 after rerank is under 0.85, and under the fused top 5. Its verdict and `docs/results/0004-exit-run.json` are unchanged.

**Source documents.** The source documents of the evaluation fixtures are archived in `evals/sources/` with their hashes (`sources.json`). The Citizens 2023 stipulated judgment is recorded by URL and hash only and is not committed.

## Why

### The corpus records and IDs

- **What it does.** Every paragraph of Part 1005 has an ID the eCFR or its numbering gives it, a legal status by source and a label by source or by review, so a citation names a paragraph that exists.
- **What it changed and cost.** The parser gained the appendices, the successor check and three anchored rules, which the source's own defects made necessary. Ten procedures were written and reviewed.
- **Why it over the alternative.** The eCFR renderer gives no IDs to Supplement I and repeats Appendix A's ids under every form, so no reader of that file gives one ID per paragraph. Anchored rules turn a later change in the source into an error, not a wrong ID.

### The label rule

- **Why it over another convention.** A CFR paragraph reference means the paragraph with its subordinate paragraphs (Office of the Federal Register, *Document Drafting Handbook*, p. 64: "a whole paragraph, including its subordinate paragraphs"), and the CFPB cites a lead-in with its item at the lead-in, `12 C.F.R. § 1005.11(c)(2)` in the 2022 Bank of America order, ¶77 (`evals/sources/cfpb-bank-of-america-2022-consent-order.pdf`).
- **Why the step-2 labels stay.** They are the record of ADR 0004's counted run, kept beside the new one; re-labelling them would make that record no longer the record.

### Content format 2

- **What it does.** A lead-in and its list items each carry the other's text, so either one's chunk holds the lead-in's words and its items' text.
- **What it changed and cost.**
  - The corpus was embedded twice, about 85 minutes at the current quota.
  - One recording of 144 rerank calls, each billed one search unit. That is an observation on one deployment, not a published rule.
  - The largest N2 record with the longest query is 3,740 + 32 tokens counted with cl100k_base, a proxy, against 4,096 tokens: the context window in Foundry's model catalog for this deployment, and the per-document default the cohere SDK documents. What Foundry does above it is not established.
- **Why it over the alternative.**
  - None of nine checked components does the job. Parent-document and auto-merging retrievers return the parent in place of the cited paragraph. Header and section splitters do not see the paragraph nodes. A layout chunker merges list items and drops the eCFR ids. Contextual retrieval is model-written. Late chunking needs a different embedding output.
  - Format 2 met both pre-registered gates against format 1.

### The versioned load

- **What it does.** The tiers see one complete snapshot at every moment; a failed, partial or second load changes nothing they read.
- **What it changed and cost.**
  - Revision 0005 changed, before it was applied on Azure.
  - A load takes an advisory lock and writes the version rows first.
  - The residual window above is recorded, not closed.
- **Why it over the alternative.**
  - Truncating and refilling leaves the tiers an empty, then partial, table for the length of the load.
  - One transaction with an insert written here would replace the vendor's insert with own code, and truncating inside it holds an exclusive lock, so the tier searches would wait for the load.
  - Refusing a second load, rather than making it wait, leaves the first load's result and tells the operator.

### Labels and the review

- **What it does.** A restricted procedure is readable by `tier_full` only, and its label is the one written in its reviewed file. The loader copies the label and never chooses one, and the database refuses a mislabelled procedure row too.
- **What it changed and cost.**
  - No existing committed corpus byte changed; each step-8 snapshot gained copies of its procedure files.
  - The checks are made on every load, against the snapshot's own copies of the procedure files.
- **Why it over the alternative.**
  - Writing `public` into every record of the committed chunk files would have changed the inputs of the counted comparison, along with its snapshot and row IDs. So would recording an embed date in the two counted manifests. A counted run's inputs stay as committed.
  - A default label would let a procedure without one load as public.

### PostgreSQL 18

- **What it does.** The local database and the server both run PostgreSQL 18.
- **What it changed and cost.** One in-place, irreversible upgrade of the server. Its pre-upgrade validation passed, and no scale-up was needed.
- **Why it over the alternative.** Moving in this step keeps one engine locally and on Azure, and puts the irreversible upgrade on a server that holds only the corpus and test data, rather than on the deployed slice at step 18, where differences of 18 would first show under use. Azure Database for PostgreSQL offers 18, supported until November 14, 2030 against 17's November 8, 2029; ADR 0005 left the move to this step.

### The source documents and the procedure copies

- **The archive.** The fixtures' source documents are kept with their hashes, so a fixture can be checked against a document that has since moved or been archived by its publisher.
- **The copies.** A snapshot that carries its inputs loads unchanged after a later procedure revision.

## Rejected

- An explicit `max_tokens_per_doc` on rerank: it would change the request bodies of the counted run's cassettes.
- Writing the access label into every committed record, and recording an embed date in the committed manifests: both rewrite the counted run's inputs.
- Keeping superseded procedure versions in the corpus: paragraph IDs carry no version, so a label would match the old and the new text.
- Putting the version into the paragraph ID: every procedure citation ID would change on a revision, with a new embed and new cassettes.

## Limits

- The lock window above.
- A load cannot prove that a review preceded an embed. For the two committed arms the commit order does.
- G1 rests on reranked lists the tie report marks not determinable.
- The rerank token count is a proxy measurement.

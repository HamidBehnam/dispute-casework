"""The paired comparison of the step-8 corpus configurations, as pre-registered.

Three arms run the same retrieval on the same queries: S2, the step-2 files; N1,
the step-8 corpus in content format 1; N2, the same corpus in content format 2.
Each arm's corpus is loaded and made active in turn, and every query is scored
by recall@k through ir-measures inside the DeepEval metric of the exit test.
N2 ships when it is not worse than N1, by a stated margin, on the fused top 20
and on the top 5 after rerank.
"""

import asyncio
import json
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import date
from functools import partial
from importlib.metadata import version
from pathlib import Path
from statistics import fmean
from typing import Any
from unittest.mock import ANY, patch

import numpy as np
import numpy.typing as npt
import pytest
from deepeval.test_case import LLMTestCase
from langchain_core.documents import Document
from langchain_postgres import Column, PGEngine, PGVectorStore
from langchain_postgres.v2.hybrid_search_config import (
    HybridSearchConfig,
    reciprocal_rank_fusion,
)
from langchain_postgres.v2.indexes import DistanceStrategy
from psycopg import Connection
from scipy.stats import binomtest, bootstrap
from test_exit import Outcome, Query, RecallAtK, cell, paragraph_ids, rank, scores
from test_rls import EMBEDDING, insert_snapshot

from dispute_casework import retrieval
from dispute_casework.corpus import (
    DEFAULT_SNAPSHOT_DIR,
    MANIFEST,
    SNAPSHOT,
    SNAPSHOT_DIR,
    activate,
    load,
    read_corpus,
    sha256,
    verified_manifest,
)
from dispute_casework.database import LOADER, DatabaseSettings, connect
from dispute_casework.ecfr import ACCESS_LABEL
from dispute_casework.engines import engine
from dispute_casework.foundry import (
    EMBEDDING_DIMENSIONS,
    FoundrySettings,
    embeddings,
    reranker,
)
from dispute_casework.retrieval import (
    CANDIDATES,
    ID_COLUMN,
    LEG_TOP_K,
    RRF_K,
    TABLE,
    TSV_COLUMN,
    embed,
    hybrid_config,
    open_store,
    rerank,
    retrieve,
)

FUSED, RERANKED = "hybrid", "hybrid_rerank"
RERANK_TOP_N = 5
MARGIN = 0.05
CONFIDENCE_LEVEL = 0.95
RESAMPLES = 9999
SEED = 8
GATE_STRATA = ("exact-term", "paraphrased", "hierarchical")
GATE_D_THRESHOLD = 0.85
TIE_CUTS = (CANDIDATES, RERANK_TOP_N)
NOT_EVERY_ORDER = (
    "the check tries the recorded order and two others, not every order; "
    "a query not listed is not shown insensitive"
)
CUT_BY_LIMIT = (
    "rows tied with the 40th row of this leg may have been cut by the LIMIT "
    "and are not carried"
)
REPLAY = (
    "each arm's replay loads exactly as recorded, alone into an emptied table, "
    "in the order S2, N1, N2; a later change of the table's layout or of the "
    "load order can stop the cassette matching"
)
RERANK_NOT_CARRIED = (
    "the rerank response returns relevance scores for the top 5 only (top_n=5)"
)


@dataclass(frozen=True)
class ArmOutcome(Outcome):
    """An outcome with the rows each leg passed to the fusion, in the order received,
    and the relevance scores of the reranked five."""

    legs: tuple[list[dict[str, Any]], list[dict[str, Any]]] = ([], [])
    rerank_scores: list[float] = field(default_factory=list)


def measure_arm(
    store: PGVectorStore,
    vectors: list[list[float]],
    rerank: Callable[[str, list[Document], int], list[Document]],
    queries: list[Query],
) -> list[ArmOutcome]:
    """The paragraph IDs of the fused twenty and of the reranked five, best first,
    with the rows of both legs and the rerank scores."""
    responses: list[Any] = []
    outcomes = []
    with (
        patch.object(
            retrieval, "reciprocal_rank_fusion", wraps=reciprocal_rank_fusion
        ) as fusion,
        patch.object(retrieval, "reranker", side_effect=partial(recording, responses)),
    ):
        for query, vector in zip(queries, vectors, strict=True):
            candidates = retrieve(store, vector, query.keywords)
            dense, keyword = fusion.call_args.args[:2]
            responses.clear()
            reranked = rerank(query.text, candidates, RERANK_TOP_N)
            outcomes.append(
                ArmOutcome(
                    query=query,
                    ranked={
                        FUSED: paragraph_ids(candidates),
                        RERANKED: paragraph_ids(reranked),
                    },
                    keyword_leg_rows={},
                    dense_leg=[],
                    legs=(leg_rows(dense), leg_rows(keyword)),
                    rerank_scores=[
                        result.relevance_score
                        for response in responses
                        for result in response.results
                    ],
                )
            )
    return outcomes


@dataclass(frozen=True)
class RecordingReranker:
    """The rerank client, keeping each response it returns."""

    client: Any
    responses: list[Any]

    def rerank(self, **request: Any) -> Any:
        response = self.client.rerank(**request)
        self.responses.append(response)
        return response


def recording(responses: list[Any], settings: FoundrySettings) -> RecordingReranker:
    return RecordingReranker(reranker(settings), responses)


def leg_rows(rows: Any) -> list[dict[str, Any]]:
    return [
        {"paragraph_id": row["paragraph_id"], "distance": row["distance"]}
        for row in rows
    ]


def paired(x: list[float], y: list[float]) -> dict[str, Any]:
    """X against Y, query by query, with the bootstrap bound the margin is tested on."""
    differences = np.subtract(x, y)
    higher, lower = int((differences > 0).sum()), int((differences < 0).sum())
    bound = lower_bound(np.asarray(x), np.asarray(y))
    return {
        "higher": higher,
        "lower": lower,
        "ties": len(differences) - higher - lower,
        "mean_difference": float(differences.mean()),
        "lower_bound": bound,
        "sign_test_p": float(binomtest(higher, higher + lower, 0.5).pvalue)
        if higher + lower
        else None,
        "verdict": "met" if bound > -MARGIN else "not met",
    }


def lower_bound(x: npt.NDArray[np.float64], y: npt.NDArray[np.float64]) -> float:
    """The one-sided lower bound of the mean of x − y, by a paired bootstrap.

    Percentile, because per-query recall takes few values and the BCa interval
    of a degenerate bootstrap distribution may be NaN.
    """
    result = bootstrap(
        (x, y),
        mean_difference,
        paired=True,
        n_resamples=RESAMPLES,
        confidence_level=CONFIDENCE_LEVEL,
        alternative="greater",
        method="percentile",
        rng=SEED,
    )
    return float(result.confidence_interval.low)


def mean_difference(
    a: npt.NDArray[np.float64], b: npt.NDArray[np.float64], axis: int = -1
) -> npt.NDArray[np.float64]:
    return np.mean(a - b, axis=axis)


def results(measured: dict[str, list[ArmOutcome]]) -> dict[str, Any]:
    """The results file: per-stratum cells, the gates, the reported comparisons."""
    arms: dict[str, list[Outcome]] = {arm: list(rows) for arm, rows in measured.items()}
    cuts = ((FUSED, 20), (FUSED, 5), (RERANKED, 5))
    recalls = {
        (arm, path, k): scores(outcomes, path, k)
        for arm, outcomes in arms.items()
        for path, k in cuts
    }
    strata = {outcome.query.stratum: None for outcome in arms["N1"]}
    members = {
        stratum: [
            number
            for number, outcome in enumerate(arms["N1"])
            if outcome.query.stratum == stratum
        ]
        for stratum in strata
    }
    gated = [number for stratum in GATE_STRATA for number in members[stratum]]

    def summary(arm: str, path: str, k: int, numbers: list[int]) -> dict[str, Any]:
        return cell(
            [arms[arm][number] for number in numbers],
            path,
            k,
            [recalls[(arm, path, k)][number] for number in numbers],
        )

    def compared(
        x: str, y: str, path: str, k: int, numbers: list[int]
    ) -> dict[str, Any]:
        return paired(
            [recalls[(x, path, k)][number] for number in numbers],
            [recalls[(y, path, k)][number] for number in numbers],
        )

    gates = {
        "G1_rerank_stage": compared("N2", "N1", RERANKED, 5, gated),
        "G2_retrieval_stage": compared("N2", "N1", FUSED, 20, gated),
    }
    r1 = compared("N2", "N1", RERANKED, 5, members["hierarchical"])
    ships = all(gate["verdict"] == "met" for gate in gates.values())
    return {
        "method": {
            "margin": MARGIN,
            "confidence_level": CONFIDENCE_LEVEL,
            "bootstrap": {"method": "percentile", "resamples": RESAMPLES, "seed": SEED},
            "gate_strata": list(GATE_STRATA),
            "versions": {
                package: version(package)
                for package in (
                    "deepeval",
                    "ir-measures",
                    "pytrec-eval-terrier",
                    "scipy",
                    "langchain-postgres",
                    "numpy",
                )
            },
        },
        "arms": {
            arm: {
                "gate_strata": {
                    f"{path}_recall_at_{k}": summary(arm, path, k, gated)
                    for path, k in cuts
                },
                "strata": {
                    stratum: {
                        f"{path}_recall_at_{k}": summary(arm, path, k, numbers)
                        for path, k in cuts
                    }
                    for stratum, numbers in members.items()
                },
            }
            for arm in arms
        },
        "gates": gates,
        "reported": {
            "R1_hierarchical": without_verdict(r1)
            | {
                "superiority": r1["higher"] > r1["lower"]
                and r1["sign_test_p"] is not None
                and r1["sign_test_p"] < 0.05
            },
            "R2_against_step_2": {
                "label": "rule and added rows together",
                **{
                    f"{arm}_{path}_at_{k}": without_verdict(
                        compared(arm, "S2", path, k, gated)
                    )
                    for arm in ("N1", "N2")
                    for path, k in ((FUSED, 20), (RERANKED, 5))
                },
            },
            "R3_gate_d_on_N2": {
                "recall_at_5_after_rerank": fmean(
                    recalls[("N2", RERANKED, 5)][number] for number in gated
                ),
                "threshold": GATE_D_THRESHOLD,
                "fused_recall_at_5": fmean(
                    recalls[("N2", FUSED, 5)][number] for number in gated
                ),
            },
        },
        "ships": ships,
        "default_arm": "N2" if ships else "N1",
        "ties": {
            "addition": "reported addition, made before the live run",
            "statement": NOT_EVERY_ORDER,
            "replay": REPLAY,
            "arms": {arm: tie_report(outcomes) for arm, outcomes in measured.items()},
        },
        "queries": [
            {
                "number": number + 1,
                "stratum": outcome.query.stratum,
                "ranks": {
                    paragraph_id: {
                        f"{arm}_{path}": rank(
                            paragraph_id, arms[arm][number].ranked[path]
                        )
                        for arm in arms
                        for path in (FUSED, RERANKED)
                    }
                    for paragraph_id in outcome.query.expected
                },
            }
            for number, outcome in enumerate(arms["N1"])
        ],
    }


def without_verdict(comparison: dict[str, Any]) -> dict[str, Any]:
    """A reported comparison: the paired counts and test, with no margin verdict."""
    return {key: value for key, value in comparison.items() if key != "verdict"}


def tie_report(outcomes: list[ArmOutcome]) -> dict[str, Any]:
    """Per path, the queries whose recall could change under another order of
    rows with equal scores, as far as the recorded rows show it."""
    numbered = list(enumerate(outcomes, start=1))
    sensitive: dict[int, list[dict[str, Any]]] = {k: [] for k in TIE_CUTS}
    for number, outcome in numbered:
        for k, recalls in tie_recalls(outcome).items():
            if len(set(recalls.values())) > 1:
                sensitive[k].append({"number": number} | recalls)
    leg_ties = [n for n, outcome in numbered if any(map(leg_has_ties, outcome.legs))]
    full_legs = [
        n
        for n, outcome in numbered
        if any(len(leg) == LEG_TOP_K for leg in outcome.legs)
    ]
    fused_ties = [n for n, outcome in numbered if fused_ties_in_candidates(outcome)]
    open_candidates = sorted(set(leg_ties) | set(full_legs) | set(fused_ties))
    return {
        **{
            f"{FUSED}_at_{k}": {"tie_sensitive": rows, "count": len(rows)}
            for k, rows in sensitive.items()
        },
        "queries_with_a_leg_tie": len(leg_ties),
        "full_legs": {"statement": CUT_BY_LIMIT, "queries": full_legs},
        f"{RERANKED}_at_{RERANK_TOP_N}": {
            "not carried": RERANK_NOT_CARRIED,
            "not_determinable": open_candidates,
            "as_recorded": [n for n, _ in numbered if n not in open_candidates],
            "ties_within_top_5": [
                n for n, outcome in numbered if has_ties(outcome.rerank_scores)
            ],
        },
    }


def tie_recalls(outcome: ArmOutcome) -> dict[int, dict[str, float]]:
    """Recall at each cut-off as recorded, and with the expected IDs first and
    last among the rows of equal score, ranked by the vendor's fusion."""
    expected = set(outcome.query.expected)
    reordered = {
        name: fused_order(outcome.legs, expected, expected_first)
        for name, expected_first in (("expected_first", True), ("expected_last", False))
    }
    return {
        k: {
            "recorded": recall_at(outcome.ranked[FUSED], expected, k),
            **{
                name: recall_at(order, expected, k) for name, order in reordered.items()
            },
        }
        for k in TIE_CUTS
    }


def fused_order(
    legs: tuple[list[dict[str, Any]], list[dict[str, Any]]],
    expected: set[str],
    expected_first: bool,
) -> list[str]:
    def after(row: dict[str, Any]) -> bool:
        return (row["paragraph_id"] in expected) != expected_first

    # The vendor sorts each leg and the fused list by score with a stable sort,
    # so rows put in this order beforehand keep it among rows of equal score.
    dense, keyword = (sorted(leg, key=after) for leg in legs)
    fused = fused_rows(dense, keyword)
    return [
        row["paragraph_id"]
        for row in sorted(sorted(fused, key=after), key=lambda row: -row["distance"])
    ]


def fused_rows(
    dense: list[dict[str, Any]], keyword: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    return list(
        reciprocal_rank_fusion(
            dense,  # type: ignore[arg-type]
            keyword,  # type: ignore[arg-type]
            rrf_k=RRF_K,
            fetch_top_k=len(dense) + len(keyword),
            distance_strategy=DistanceStrategy.COSINE_DISTANCE,
        )
    )


def fused_ties_in_candidates(outcome: ArmOutcome) -> bool:
    """A group of equal fused score with a row among the candidates and another row."""
    fused = fused_rows(*outcome.legs)
    counts = Counter(row["distance"] for row in fused)
    return any(counts[row["distance"]] > 1 for row in fused[:CANDIDATES])


def has_ties(scores: list[float]) -> bool:
    return len(set(scores)) < len(scores)


def leg_has_ties(leg: list[dict[str, Any]]) -> bool:
    return has_ties([row["distance"] for row in leg])


def recall_at(ranked: list[str], expected: set[str], k: int) -> float:
    """Recall@k of one order, scored by the comparison's metric through ir-measures."""
    return RecallAtK(k).measure(
        LLMTestCase(
            input="tie order", context=sorted(expected), retrieval_context=ranked
        )
    )


INSTRUMENT_QUERIES = [
    Query("citation", "1005.11(c)", ["citation-1"], "dispute"),
    Query("exact-term", "missed in X only", ["in-y-only"], "dispute"),
    Query("paraphrased", "missed in both", ["in-neither"], "dispute"),
    Query("hierarchical", "found in X only", ["in-x-only"], "dispute"),
    Query("hierarchical", "found in both", ["in-both"], "dispute"),
]
CORPORA = {
    "instrument-x": ["citation-1", "in-x-only", "in-both"],
    "instrument-y": ["citation-1", "in-y-only", "in-both"],
}


def keep_first(query: str, candidates: list[Document], top_n: int) -> list[Document]:
    return candidates[:top_n]


@pytest.fixture
def instrument_arms(
    database: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
    engines: dict[str, PGEngine],
    settings: FoundrySettings,
) -> Iterator[dict[str, list[ArmOutcome]]]:
    """Two fixture corpora, each loaded and made active in turn, then measured."""
    measured = {}
    store = open_store(engines["tier_full"], settings)
    for snapshot_id, held in CORPORA.items():
        rows = [(paragraph_id, "public") for paragraph_id in held]
        with loader_grant():
            insert_snapshot(database, settings, snapshot_id, rows)
            with connect(database, options=f"-c role={LOADER}") as loader:
                activate(loader, snapshot_id, {"chunks": {"procedure": len(rows)}})
        measured[snapshot_id] = measure_arm(
            store,
            EMBEDDING.embed_documents([query.text for query in INSTRUMENT_QUERIES]),
            keep_first,
            INSTRUMENT_QUERIES,
        )
    yield measured
    with loader_grant():
        load(database, SNAPSHOT_DIR, settings)


def test_the_instrument_records_every_outcome(
    instrument_arms: dict[str, list[ArmOutcome]],
) -> None:
    x, y = instrument_arms["instrument-x"], instrument_arms["instrument-y"]
    failing = results({"S2": x, "N1": y, "N2": x})
    met = results({"S2": x, "N1": x, "N2": x})

    ranks = {
        query["stratum"] + ":" + next(iter(query["ranks"])): query["ranks"]
        for query in failing["queries"]
    }
    assert ranks["citation:citation-1"]["citation-1"]["N1_hybrid_rerank"] is not None
    assert failing["arms"]["N1"]["strata"]["citation"]["hybrid_recall_at_20"] == {
        "mean_recall": 1.0,
        "found": 1,
        "expected": 1,
        "queries_with_every_expected_id": 1,
        "share_of_queries_with_every_expected_id_interval": ANY,
    }
    assert ranks["exact-term:in-y-only"]["in-y-only"]["N2_hybrid_rerank"] is None
    assert ranks["exact-term:in-y-only"]["in-y-only"]["N1_hybrid_rerank"] is not None
    assert ranks["paraphrased:in-neither"]["in-neither"] == {
        f"{arm}_{path}": None
        for arm in ("S2", "N1", "N2")
        for path in (FUSED, RERANKED)
    }
    gate = failing["gates"]["G1_rerank_stage"]
    assert (gate["higher"], gate["lower"], gate["ties"]) == (1, 1, 2)
    assert gate["verdict"] == "not met"
    assert failing["ships"] is False and failing["default_arm"] == "N1"
    assert met["gates"]["G1_rerank_stage"]["verdict"] == "met"
    assert met["gates"]["G2_retrieval_stage"]["verdict"] == "met"
    assert met["ships"] is True and met["default_arm"] == "N2"
    assert failing["ties"]["replay"] == REPLAY
    assert len(failing["queries"]) == 5
    assert failing["arms"]["N1"]["gate_strata"]["hybrid_recall_at_20"]["expected"] == 4


def leg(*rows: tuple[str, float]) -> list[dict[str, Any]]:
    return [{"paragraph_id": pid, "distance": distance} for pid, distance in rows]


def constructed(
    dense: list[dict[str, Any]],
    keyword: list[dict[str, Any]],
    rerank_scores: tuple[float, ...] = (0.9, 0.8, 0.7, 0.6, 0.5),
) -> ArmOutcome:
    recorded = [row["paragraph_id"] for row in fused_rows(dense, keyword)]
    return ArmOutcome(
        query=Query("hierarchical", "constructed", ["E"], "constructed"),
        ranked={FUSED: recorded[:CANDIDATES], RERANKED: recorded[:RERANK_TOP_N]},
        keyword_leg_rows={},
        dense_leg=[],
        legs=(dense, keyword),
        rerank_scores=list(rerank_scores),
    )


def test_the_tie_report_records_each_kind_of_tie() -> None:
    ranked_down = [(f"k{i}", 1 - 0.01 * i) for i in range(19)]
    outcomes = [
        # 1: E ties X at the end of the keyword leg, 21st as recorded, 20th first.
        constructed(leg(("k0", 0.01)), leg(*ranked_down, ("X", 0.1), ("E", 0.1))),
        # 2: E only in the dense leg and Z only in the keyword leg, at the same
        # rank, so their fused scores are equal at positions 20 and 21.
        constructed(
            leg(*[(f"a{i}", 0.01 * (i + 1)) for i in range(19)], ("E", 0.5)),
            leg(*[(f"a{i}", 1 - 0.01 * i) for i in range(19)], ("Z", 0.1)),
        ),
        # 3: X and Y tie below E, so E is 19th in every order.
        constructed(
            leg(("k0", 0.01)),
            leg(*ranked_down[:18], ("E", 0.2), ("X", 0.1), ("Y", 0.1)),
        ),
        # 4: a dense leg of 40 rows.
        constructed(
            leg(*[(f"d{i}", 0.01 * (i + 1)) for i in range(40)]), leg(("d0", 0.9))
        ),
        # 5: no tie, and rerank scores tied within the five.
        constructed(
            leg(("E", 0.01), ("Q", 0.02)), leg(("E", 0.9)), (0.9, 0.9, 0.5, 0.4, 0.3)
        ),
    ]
    report = tie_report(outcomes)

    assert report["hybrid_at_20"]["tie_sensitive"] == [
        {"number": 1, "recorded": 0.0, "expected_first": 1.0, "expected_last": 0.0},
        {"number": 2, "recorded": 1.0, "expected_first": 1.0, "expected_last": 0.0},
    ]
    assert report["hybrid_at_5"]["tie_sensitive"] == []
    assert report["queries_with_a_leg_tie"] == 2
    assert report["full_legs"] == {"statement": CUT_BY_LIMIT, "queries": [4]}
    assert report["hybrid_rerank_at_5"] == {
        "not carried": RERANK_NOT_CARRIED,
        "not_determinable": [1, 2, 3, 4],
        "as_recorded": [5],
        "ties_within_top_5": [5],
    }


ARM_DIRECTORIES = {
    "S2": SNAPSHOT_DIR,
    "N1": Path("corpus/ecfr") / f"{SNAPSHOT}-content-format-1",
    "N2": Path("corpus/ecfr") / f"{SNAPSHOT}-content-format-2",
}
ARM_FORMATS = {"S2": "1", "N1": "1", "N2": "2"}
COMPARISON = Path(__file__).parents[1] / "docs/results/0011-corpus-comparison.json"
QUERIES_08 = [
    Query(query["stratum"], query["text"], query["expected"], query["keywords"])
    for query in json.loads(
        (Path(__file__).parent / "queries-08.json").read_text(encoding="utf-8")
    )
]


RECORDED_SCHEMA = "step8"
RECORDED_TABLE = f"{RECORDED_SCHEMA}.{TABLE}"
RECORDED_METADATA_COLUMNS = [
    "paragraph_id",
    "part",
    "section",
    "source",
    "legal_status",
    "snapshot",
    "access_label",
    "corpus_snapshot",
    "procedure_id",
    "procedure_version",
]


def recorded_store(store_engine: PGEngine, settings: FoundrySettings) -> PGVectorStore:
    """The store configuration of the recorded run, on its table in RECORDED_SCHEMA."""
    return PGVectorStore.create_sync(
        store_engine,
        embeddings(settings),
        TABLE,
        schema_name=RECORDED_SCHEMA,
        id_column=ID_COLUMN,
        metadata_columns=RECORDED_METADATA_COLUMNS,
        distance_strategy=DistanceStrategy.COSINE_DISTANCE,
        hybrid_search_config=hybrid_config(""),
    )


@pytest.fixture(scope="module")
def recorded_table(runner: DatabaseSettings) -> None:
    """The chunk table as the run was recorded on it, before own_text, read by
    tier_full under the chunk table's policy and written by the loader.

    The vendor's searches order tied rows as Postgres returns them, and a wider
    row moves them, so the recorded run is replayed on these columns.
    """
    with connect(runner, autocommit=True) as connection:
        connection.execute(
            f"CREATE SCHEMA {RECORDED_SCHEMA} AUTHORIZATION corpus_owner"
        )
    runner_engine = engine(runner, pool_size=1, max_overflow=0)
    try:
        runner_engine.init_vectorstore_table(
            TABLE,
            EMBEDDING_DIMENSIONS,
            schema_name=RECORDED_SCHEMA,
            id_column=ID_COLUMN,
            metadata_columns=[
                Column("paragraph_id", "TEXT", nullable=False),
                Column("part", "TEXT", nullable=False),
                Column("section", "TEXT", nullable=False),
                Column("source", "TEXT", nullable=False),
                Column("legal_status", "TEXT", nullable=False),
                Column("snapshot", "DATE", nullable=False),
                Column("access_label", "TEXT", nullable=False),
                Column("corpus_snapshot", "TEXT", nullable=False),
                Column("procedure_id", "TEXT"),
                Column("procedure_version", "TEXT"),
            ],
            store_metadata=False,
            overwrite_existing=False,
            hybrid_search_config=HybridSearchConfig(tsv_column=TSV_COLUMN),
        )
    finally:
        asyncio.run(runner_engine.close())
    with connect(runner, autocommit=True) as connection:
        for statement in (
            f"ALTER TABLE {RECORDED_TABLE} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE {RECORDED_TABLE} FORCE ROW LEVEL SECURITY",
            f"CREATE POLICY tier_full ON {RECORDED_TABLE} FOR SELECT TO tier_full"
            " USING (access_label = ANY(ARRAY['public', 'restricted'])"
            " AND corpus_snapshot = (SELECT snapshot_id FROM corpus.corpus_snapshots"
            " WHERE active))",
            f"CREATE POLICY corpus_loader ON {RECORDED_TABLE} FOR ALL TO corpus_loader"
            " USING (true) WITH CHECK (true)",
            f"ALTER TABLE {RECORDED_TABLE} OWNER TO corpus_owner",
            f"GRANT USAGE ON SCHEMA {RECORDED_SCHEMA} TO tier_full, corpus_loader",
            f"GRANT SELECT, INSERT, UPDATE ON {RECORDED_TABLE} TO corpus_loader",
            f"GRANT SELECT ON {RECORDED_TABLE} TO tier_full",
        ):
            connection.execute(statement)


def columns(connection: Connection[Any], table: str) -> list[tuple[str, str, bool]]:
    return connection.execute(
        "SELECT attname, format_type(atttypid, atttypmod), attnotnull"
        " FROM pg_attribute WHERE attrelid = %s::regclass"
        " AND attnum > 0 AND NOT attisdropped ORDER BY attnum",
        (table,),
    ).fetchall()


@pytest.mark.usefixtures("recorded_table")
def test_the_recorded_table_has_the_chunk_tables_columns_before_own_text(
    superuser: DatabaseSettings,
) -> None:
    with connect(superuser) as connection:
        recorded = columns(connection, RECORDED_TABLE)
        chunks = columns(connection, "corpus.chunks")
    assert chunks[-1] == ("own_text", "text", True)
    assert recorded == chunks[:-1]


def emptied_and_filled(
    database: DatabaseSettings,
    superuser: DatabaseSettings,
    settings: FoundrySettings,
    directory: Path,
) -> None:
    """The arm's rows alone in the emptied recorded table, so that they lie in it
    as they lay when the run was recorded, inserted with the IDs and fields `load`
    gives them; its snapshot is made the active one."""
    manifest, chunks, vectors = read_corpus(directory)
    snapshot_id = sha256(directory / MANIFEST)
    with connect(superuser) as connection:
        connection.execute(f"TRUNCATE {RECORDED_TABLE}")
    with connect(database, options=f"-c role={LOADER}") as loader:
        loader.execute(
            "INSERT INTO corpus.corpus_snapshots (snapshot_id, ecfr_date)"
            " VALUES (%s, %s) ON CONFLICT (snapshot_id) DO NOTHING",
            (snapshot_id, manifest["snapshot"]),
        )
        loader.execute(
            "UPDATE corpus.corpus_snapshots SET active = false"
            " WHERE active AND snapshot_id <> %s",
            (snapshot_id,),
        )
        loader.execute(
            "UPDATE corpus.corpus_snapshots SET active = true WHERE snapshot_id = %s",
            (snapshot_id,),
        )
    loader_engine = engine(
        database, pool_size=1, max_overflow=0, options=f"-c role={LOADER}"
    )
    try:
        recorded_store(loader_engine, settings).add_embeddings(
            texts=[chunk["content"] for chunk in chunks],
            embeddings=vectors.tolist(),
            metadatas=[
                {
                    name: chunk[name]
                    for name in RECORDED_METADATA_COLUMNS
                    if name in chunk
                }
                | {
                    "snapshot": date.fromisoformat(manifest["snapshot"]),
                    "access_label": chunk["access_label"]
                    if chunk["source"] == "procedure"
                    else ACCESS_LABEL[chunk["source"]],
                    "corpus_snapshot": snapshot_id,
                }
                for chunk in chunks
            ],
            ids=[
                str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL, f"{snapshot_id}:{chunk['paragraph_id']}"
                    )
                )
                for chunk in chunks
            ],
        )
    finally:
        asyncio.run(loader_engine.close())


@pytest.fixture
def compared_arms(
    database: DatabaseSettings,
    superuser: DatabaseSettings,
    loader_grant: Callable[[], AbstractContextManager[None]],
    engines: dict[str, PGEngine],
    settings: FoundrySettings,
    recorded_table: None,
) -> Iterator[dict[str, list[ArmOutcome]]]:
    """S2, N1 and N2, each alone in the recorded table and measured."""
    vectors = embed(settings, [query.text for query in QUERIES_08])
    measured = {}
    for arm, directory in ARM_DIRECTORIES.items():
        with loader_grant():
            emptied_and_filled(database, superuser, settings, directory)
        measured[arm] = measure_arm(
            recorded_store(engines["tier_full"], settings),
            vectors,
            partial(rerank, settings),
            QUERIES_08,
        )
    yield measured
    with loader_grant():
        load(database, SNAPSHOT_DIR, settings)


@pytest.mark.vcr
def test_the_comparison_results_file_is_current(
    compared_arms: dict[str, list[ArmOutcome]], tmp_path: Path
) -> None:
    generated = json.dumps(results(compared_arms), indent=2, sort_keys=True) + "\n"
    if generated != COMPARISON.read_text(encoding="utf-8"):
        regenerated = tmp_path / COMPARISON.name
        regenerated.write_text(generated, encoding="utf-8")
        pytest.fail(
            f"{COMPARISON} is not what the recorded run produces; "
            f"the regenerated file is {regenerated}"
        )


def test_the_default_snapshot_is_the_published_default_arm() -> None:
    default_arm = json.loads(COMPARISON.read_text(encoding="utf-8"))["default_arm"]
    assert DEFAULT_SNAPSHOT_DIR == ARM_DIRECTORIES[default_arm]
    manifest = verified_manifest(DEFAULT_SNAPSHOT_DIR)
    assert manifest["content_format_version"] == ARM_FORMATS[default_arm]

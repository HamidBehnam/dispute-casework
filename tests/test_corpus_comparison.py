"""The paired comparison of the step-8 corpus configurations, as pre-registered.

Three arms run the same retrieval on the same queries: S2, the step-2 files; N1,
the step-8 corpus in content format 1; N2, the same corpus in content format 2.
Each arm's corpus is loaded and made active in turn, and every query is scored
by recall@k through ir-measures inside the DeepEval metric of the exit test.
N2 ships when it is not worse than N1, by a stated margin, on the fused top 20
and on the top 5 after rerank.
"""

import json
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from statistics import fmean
from typing import Any
from unittest.mock import ANY

import numpy as np
import numpy.typing as npt
import pytest
from langchain_core.documents import Document
from langchain_postgres import PGEngine, PGVectorStore
from scipy.stats import binomtest, bootstrap
from test_exit import Outcome, Query, cell, paragraph_ids, rank, scores
from test_rls import EMBEDDING, insert_snapshot

from dispute_casework.corpus import SNAPSHOT_DIR, activate, load
from dispute_casework.database import DatabaseSettings
from dispute_casework.foundry import FoundrySettings
from dispute_casework.retrieval import open_store, retrieve

FUSED, RERANKED = "hybrid", "hybrid_rerank"
RERANK_TOP_N = 5
MARGIN = 0.05
CONFIDENCE_LEVEL = 0.95
RESAMPLES = 9999
SEED = 8
GATE_STRATA = ("exact-term", "paraphrased", "hierarchical")
GATE_D_THRESHOLD = 0.85


def measure_arm(
    store: PGVectorStore,
    embed_queries: Callable[[list[str]], list[list[float]]],
    rerank: Callable[[str, list[Document], int], list[Document]],
    queries: list[Query],
) -> list[Outcome]:
    """The paragraph IDs of the fused twenty and of the reranked five, best first."""
    outcomes = []
    for query, vector in zip(
        queries, embed_queries([query.text for query in queries]), strict=True
    ):
        candidates = retrieve(store, vector, query.keywords)
        reranked = rerank(query.text, candidates, RERANK_TOP_N)
        outcomes.append(
            Outcome(
                query=query,
                ranked={
                    FUSED: paragraph_ids(candidates),
                    RERANKED: paragraph_ids(reranked),
                },
                keyword_leg_rows={},
                dense_leg=[],
            )
        )
    return outcomes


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


def results(arms: dict[str, list[Outcome]]) -> dict[str, Any]:
    """The results file: per-stratum cells, the gates, the reported comparisons."""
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
            "R1_hierarchical": r1
            | {
                "superiority": r1["higher"] > r1["lower"]
                and r1["sign_test_p"] is not None
                and r1["sign_test_p"] < 0.05
            },
            "R2_against_step_2": {
                f"{arm}_{path}_at_{k}": compared(arm, "S2", path, k, gated)
                for arm in ("N1", "N2")
                for path, k in ((FUSED, 20), (RERANKED, 5))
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
) -> Iterator[dict[str, list[Outcome]]]:
    """Two fixture corpora, each loaded and made active in turn, then measured."""
    measured = {}
    store = open_store(engines["tier_full"], settings)
    for snapshot_id, held in CORPORA.items():
        rows = [(paragraph_id, "public") for paragraph_id in held]
        with loader_grant():
            insert_snapshot(database, settings, snapshot_id, rows)
            activate(database, snapshot_id, {"chunks": {"procedure": len(rows)}})
        measured[snapshot_id] = measure_arm(
            store, EMBEDDING.embed_documents, keep_first, INSTRUMENT_QUERIES
        )
    yield measured
    with loader_grant():
        load(database, SNAPSHOT_DIR, settings)


def test_the_instrument_records_every_outcome(
    instrument_arms: dict[str, list[Outcome]],
) -> None:
    x, y = instrument_arms["instrument-x"], instrument_arms["instrument-y"]
    failing = results({"S2": x, "N1": y, "N2": x})
    met = results({"S2": x, "N1": x, "N2": x})
    print(json.dumps({"constructed failing gate": failing, "met gate": met}, indent=2))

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
    assert len(failing["queries"]) == 5
    assert failing["arms"]["N1"]["gate_strata"]["hybrid_recall_at_20"]["expected"] == 4

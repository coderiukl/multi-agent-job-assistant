"""Retrieval evaluators: dedup-aware qrels and the conditional seniority check."""

from __future__ import annotations

import pytest

from evals.evaluators import (
    hit_at_k,
    hit_at_k_dedup,
    mrr_at_k_dedup,
    ndcg_at_k,
    ndcg_at_k_dedup,
    recall_at_k_dedup,
    unknown_seniority_after_known,
)

REFERENCE = {
    "relevant_job_ids": ["judged"],
    "relevance_by_job_id": {"judged": 3},
    "equivalent_job_ids": {"judged": ["twin"]},
}


def outputs(*job_ids: str, levels: list[str] | None = None) -> dict:
    levels = levels or ["senior"] * len(job_ids)
    return {
        "items": [
            {"job": {"job_id": job_id, "seniority_level": level}}
            for job_id, level in zip(job_ids, levels, strict=True)
        ]
    }


def test_eval_01_equivalent_posting_counts_as_the_judged_job():
    """The service kept the re-crawled copy: strict matching misses it, the
    dedup-aware metrics credit it because the user sees the same posting."""
    result = outputs("twin", "other")
    assert hit_at_k(result, REFERENCE)["score"] == 0.0
    assert ndcg_at_k(result, REFERENCE)["score"] == 0.0
    assert hit_at_k_dedup(result, REFERENCE)["score"] == 1.0
    assert recall_at_k_dedup(result, REFERENCE)["score"] == 1.0
    assert mrr_at_k_dedup(result, REFERENCE)["score"] == 1.0
    assert ndcg_at_k_dedup(result, REFERENCE)["score"] == pytest.approx(1.0)


def test_eval_02_judged_job_and_its_copy_are_credited_once():
    """Both copies listed (no dedup, e.g. raw vector hits): only the first
    position earns gain, so nDCG cannot exceed 1."""
    result = outputs("other", "twin", "judged")
    assert mrr_at_k_dedup(result, REFERENCE)["score"] == pytest.approx(0.5)
    score = ndcg_at_k_dedup(result, REFERENCE)["score"]
    strict = ndcg_at_k(outputs("other", "judged"), REFERENCE)["score"]
    assert score == pytest.approx(strict)
    assert score <= 1.0


def test_eval_03_without_equivalents_dedup_metrics_equal_strict_ones():
    reference = {k: v for k, v in REFERENCE.items() if k != "equivalent_job_ids"}
    result = outputs("other", "judged")
    strict = ndcg_at_k(result, reference)["score"]
    assert ndcg_at_k_dedup(result, reference)["score"] == strict


@pytest.mark.parametrize(
    ("filters", "expected"),
    [({}, 1.0), ({"seniority_levels": ["senior"]}, 0.0)],
)
def test_eval_04_unknown_after_known_only_with_seniority_filter(filters, expected):
    result = outputs("a", "b", levels=["unknown", "senior"])
    score = unknown_seniority_after_known({"filters": filters}, result)["score"]
    assert score == expected

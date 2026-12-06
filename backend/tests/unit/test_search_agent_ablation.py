"""The with/without-agent eval (evals.search_agent_ablation).

The agent runs for real over a scripted tool-calling LLM and a fake search
service, so these tests pin the eval's own bookkeeping: the baseline is
attempt 1, every attempt is scored, the oracle and the summary are right.
"""

from __future__ import annotations

import asyncio
from typing import Any

from app.agents.job_search_agent import JobSearchAgent
from app.schemas.job_search import JobSearchPlan, JobSearchRequest, JobSearchResult
from evals import search_agent_ablation as ablation
from tests.conftest import (
    ScriptedToolLLM,
    ai_tool_calls,
    make_job,
    make_search_result,
    tool_call,
)

QUERY = "Rust embedded intern"
REWRITE = "Embedded firmware intern"
GOOD = make_job(1, title="Embedded Firmware Intern")
OTHER = make_job(2, title="Sales Executive")
UNJUDGED = make_job(3, title="Embedded C Intern")


def example() -> dict[str, Any]:
    return {
        "inputs": {"query": QUERY, "filters": {"locations": ["Đà Nẵng"]}},
        "outputs": {
            "relevant_job_ids": [GOOD.job_id],
            "relevance_by_job_id": {GOOD.job_id: 3, OTHER.job_id: 0},
            "forbidden_job_ids": [],
        },
        "metadata": {"case_id": "retrieval_001", "language_style": "vi"},
    }


class QueryService:
    """Jobs per query, like the real hybrid search behind the analyzer."""

    def __init__(self, results: dict[str, list[Any]]) -> None:
        self.results = results

    async def search(
        self, request: JobSearchRequest, *, context: Any = None
    ) -> JobSearchResult:
        return make_search_result(self.results[request.query], query=request.query)


def plans() -> dict[str, dict[str, Any]]:
    plan = JobSearchPlan(original_query=QUERY, semantic_query=QUERY)
    return {"retrieval_001": {"source": "llm", "plan": plan.model_dump(mode="json")}}


async def run(responses: list[Any]) -> dict[str, Any]:
    service = QueryService({QUERY: [OTHER], REWRITE: [GOOD, UNJUDGED]})
    agent = JobSearchAgent(
        llm=ScriptedToolLLM(responses),  # type: ignore[arg-type]
        search_service=ablation.RecordingSearch(service),  # type: ignore[arg-type]
    )
    return await ablation.run_case(
        index=1,
        example=example(),
        plans=plans(),
        agent=agent,
        semaphore=asyncio.Semaphore(1),
    )


def switch_script() -> list[Any]:
    return [
        ai_tool_calls(
            tool_call(
                "SearchJobs", call_id="s1", query=REWRITE, rationale="Off-target."
            )
        ),
        ai_tool_calls(
            tool_call("FinishSearch", call_id="f1", attempt=2, reason="Tốt hơn.")
        ),
    ]


async def test_baseline_is_attempt_one_and_every_attempt_is_scored():
    row = await run(switch_script())

    assert row["baseline"]["job_ids"] == [OTHER.job_id]
    assert row["agent"]["job_ids"] == [GOOD.job_id, UNJUDGED.job_id]
    assert row["baseline"]["scores"]["hit_at_k"] == 0.0
    assert row["agent"]["scores"]["hit_at_k"] == 1.0
    assert [a["attempt"] for a in row["attempts"]] == [1, 2]
    assert row["attempts"][1]["scores"]["recall_at_k"] == 1.0
    assert row["attempts"][0]["filters"] == {"locations": ["Đà Nẵng"]}
    assert row["oracle"]["attempt"] == 2
    # Judged coverage and the jobs left to label on a switched case.
    assert row["baseline"]["judged_coverage"] == 1.0
    assert row["agent"]["judged_coverage"] == 0.5
    assert row["agent"]["unjudged_job_ids"] == [UNJUDGED.job_id]


async def test_kept_first_attempt_matches_the_baseline():
    row = await run([ai_tool_calls(tool_call("FinishSearch", attempt=1, reason="Ổn."))])

    assert row["agent"]["scores"] == row["baseline"]["scores"]
    assert row["agent"]["unjudged_job_ids"] == []
    assert len(row["attempts"]) == 1


async def test_cached_plan_is_used_only_for_the_original_request():
    calls: list[str] = []

    class Live:
        async def analyze(self, request: JobSearchRequest, *, context: Any = None):
            calls.append(request.query)
            return JobSearchPlan(original_query=request.query, semantic_query="live")

    cached = JobSearchPlan(original_query=QUERY, semantic_query="cached")
    original = JobSearchRequest(query=QUERY)
    ablation._case_plan.set((ablation.request_key(original), cached))
    analyzer = ablation.CachedFirstPlanAnalyzer(Live())

    assert (await analyzer.analyze(JobSearchRequest(query=QUERY.upper()))) is cached
    rewritten = await analyzer.analyze(JobSearchRequest(query=REWRITE))
    assert rewritten.semantic_query == "live"
    assert calls == [REWRITE]


async def test_summary_counts_switches_selection_and_errors():
    switched = await run(switch_script())
    kept = await run(
        [ai_tool_calls(tool_call("FinishSearch", attempt=1, reason="Ổn."))]
    )

    summary = ablation.summarize([switched, kept, {"case_id": "x", "error": "boom"}])

    assert summary["errors"] == 1
    assert summary["behaviour"]["switched_rate"] == 0.5
    assert summary["behaviour"]["searched_again_rate"] == 0.5
    assert summary["switched_cases"]["improved"] == 1
    assert summary["selection"]["picked_best_rate"] == 1.0
    assert summary["agent_vs_baseline"]["hit_at_k"]["wins"] == 1
    assert summary["agent_vs_baseline"]["hit_at_k"]["ties"] == 1
    # The oracle never scores below the agent: here it equals it.
    assert summary["quality"]["oracle"]["hit_at_k"] == 0.5
    assert summary["quality"]["agent"]["hit_at_k"] == 0.5
    assert summary["quality"]["baseline"]["hit_at_k"] == 0.0


async def test_relaxation_records_changed_filters_against_the_expected_ones():
    hard = example()
    hard["metadata"] = {
        "case_id": "retrieval_001",
        "language_style": "vi",
        "category": "location_gap",
        "relaxable_filters": ["locations"],
    }
    service = QueryService({QUERY: [], QUERY + " remote": [GOOD]})
    agent = JobSearchAgent(
        llm=ScriptedToolLLM(  # type: ignore[arg-type]
            [
                ai_tool_calls(
                    tool_call(
                        "SearchJobs",
                        call_id="s1",
                        query=QUERY + " remote",
                        rationale="No jobs in the city.",
                        locations=[],
                    )
                ),
                ai_tool_calls(
                    tool_call("FinishSearch", call_id="f1", attempt=2, reason="Nới.")
                ),
            ]
        ),
        search_service=ablation.RecordingSearch(service),  # type: ignore[arg-type]
    )
    row = await ablation.run_case(
        index=1,
        example=hard,
        plans=plans(),
        agent=agent,
        semaphore=asyncio.Semaphore(1),
    )

    assert row["category"] == "location_gap"
    assert row["baseline"]["empty"] is True
    assert row["agent"]["empty"] is False
    assert row["agent"]["relaxation"] == {
        "changed_filters": ["locations"],
        "query_rewritten": True,
        "relaxed_expected": True,
        "changed_other": [],
    }

    summary = ablation.summarize([row])
    assert summary["empty_results_rate"] == {"baseline": 1.0, "agent": 0.0}
    assert summary["relaxation"]["relaxed_expected_rate"] == 1.0
    assert summary["relaxation"]["changed_filters"] == {"locations": 1}
    assert summary["by_category"]["location_gap"]["agent_hit_at_k"] == 1.0


async def test_rows_without_relaxable_filters_have_no_relaxation_summary():
    row = await run(switch_script())

    assert "relaxed_expected" not in row["agent"]["relaxation"]
    summary = ablation.summarize([row])
    assert "relaxation" not in summary
    assert "by_category" not in summary


def test_changed_filters_and_dataset_resolution():
    assert ablation.changed_filters(
        {"locations": ["Đà Nẵng"], "skills": []},
        {"locations": [], "skills": []},
    ) == ["locations"]
    assert ablation.resolve_dataset(None) == ablation.DATASET
    assert ablation.resolve_dataset("job_search_hard.json").name == (
        "job_search_hard.json"
    )

"""The agentic job search loop (JobSearchAgent).

The LLM is a scripted tool-calling fake, so these tests pin the loop itself:
which tool calls are executed, how the budget bounds them, which attempt the
user ends up seeing, and that every failure falls back to the first search.
"""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage, ToolMessage

from app.agents.job_search_agent import JobSearchAgent
from app.schemas.job import SeniorityLevel
from app.schemas.job_search import JobSearchFilters, JobSearchRequest, JobSearchResult
from app.schemas.job_search_agent import JobSearchStopReason
from tests.conftest import (
    ScriptedToolLLM,
    ai_tool_calls,
    make_job,
    make_search_result,
    tool_call,
)

ORIGINAL_QUERY = "Rust embedded intern Đà Nẵng"


def make_request() -> JobSearchRequest:
    return JobSearchRequest(
        query=ORIGINAL_QUERY,
        filters=JobSearchFilters(
            locations=["Đà Nẵng"],
            seniority_levels=[SeniorityLevel.INTERN],
        ),
    )


class QuerySearchService:
    """Returns jobs per query; a query mapped to an exception raises it."""

    def __init__(self, results: dict[str, Any]) -> None:
        self.results = results
        self.requests: list[JobSearchRequest] = []

    async def search(
        self, request: JobSearchRequest, *, context: Any = None
    ) -> JobSearchResult:
        self.requests.append(request)
        outcome = self.results.get(request.query, [])
        if isinstance(outcome, BaseException):
            raise outcome
        return make_search_result(outcome, query=request.query)


def finish(attempt: int, reason: str = "Kết quả phù hợp.", call_id: str = "f1"):
    return tool_call("FinishSearch", call_id=call_id, attempt=attempt, reason=reason)


def search(query: str, call_id: str = "s1", **args: Any):
    return tool_call(
        "SearchJobs", call_id=call_id, query=query, rationale="Too few results.", **args
    )


def build(
    responses: list[Any], results: dict[str, Any], max_searches: int = 3
) -> tuple[JobSearchAgent, ScriptedToolLLM, QuerySearchService]:
    llm = ScriptedToolLLM(responses)
    service = QuerySearchService(results)
    agent = JobSearchAgent(
        llm=llm,  # type: ignore[arg-type]
        search_service=service,
        max_searches=max_searches,
    )
    return agent, llm, service


async def test_agent_accepts_good_first_results_with_one_decision():
    jobs = [make_job(i, title="Embedded Rust Intern") for i in range(3)]
    agent, llm, service = build(
        [ai_tool_calls(finish(1))], {ORIGINAL_QUERY: jobs}
    )

    outcome = await agent.run(make_request())

    assert [job.job.job_id for job in outcome.result.items] == [j.job_id for j in jobs]
    assert len(service.requests) == 1
    assert outcome.trace.stop_reason == JobSearchStopReason.AGENT_FINISHED
    assert outcome.trace.llm_calls == 1
    assert outcome.trace.refined is False
    assert [tool.__name__ for tool in llm.bound_tools] == ["SearchJobs", "FinishSearch"]
    # The first observation lists the jobs the agent has to judge.
    assert "Embedded Rust Intern" in llm.calls[0][1].content


async def test_agent_relaxes_a_filter_and_picks_the_better_attempt():
    relaxed = [make_job(10 + i, title="Embedded Software Intern") for i in range(4)]
    agent, llm, service = build(
        [
            ai_tool_calls(search("Embedded software intern", locations=[])),
            ai_tool_calls(finish(2, "Đã bỏ giới hạn địa điểm Đà Nẵng.")),
        ],
        {ORIGINAL_QUERY: [], "Embedded software intern": relaxed},
    )

    outcome = await agent.run(make_request())

    refined_request = service.requests[1]
    assert refined_request.filters.locations == []
    # Filters the agent did not mention are kept from the user's request.
    assert refined_request.filters.seniority_levels == [SeniorityLevel.INTERN]
    assert [hit.job.job_id for hit in outcome.result.items] == [
        job.job_id for job in relaxed
    ]
    trace = outcome.trace
    assert trace.refined is True
    assert trace.selected_attempt == 2
    assert trace.decision_reason == "Đã bỏ giới hạn địa điểm Đà Nẵng."
    assert [attempt.total for attempt in trace.attempts] == [0, 4]
    assert trace.attempts[1].rationale == "Too few results."
    # The tool result fed back to the LLM answers the tool call by id.
    tool_messages = [m for m in llm.calls[1] if isinstance(m, ToolMessage)]
    assert [m.tool_call_id for m in tool_messages] == ["s1"]
    assert "Embedded Software Intern" in tool_messages[0].content


async def test_llm_failure_falls_back_to_the_first_search():
    jobs = [make_job(0)]
    agent, _, service = build([RuntimeError("router down")], {ORIGINAL_QUERY: jobs})

    outcome = await agent.run(make_request())

    assert outcome.result.items[0].job.job_id == jobs[0].job_id
    assert outcome.trace.stop_reason == JobSearchStopReason.AGENT_ERROR
    assert outcome.trace.llm_calls == 0
    assert len(service.requests) == 1


async def test_reply_without_tool_call_keeps_the_latest_non_empty_attempt():
    second = [make_job(5)]
    agent, _, _ = build(
        [ai_tool_calls(search("python intern")), AIMessage(content="Done.")],
        {ORIGINAL_QUERY: [make_job(1)], "python intern": second},
    )

    outcome = await agent.run(make_request())

    assert outcome.trace.stop_reason == JobSearchStopReason.AGENT_STOPPED
    assert outcome.trace.selected_attempt == 2
    assert outcome.result.items[0].job.job_id == second[0].job_id


async def test_budget_bounds_searches_and_llm_calls():
    agent, llm, service = build(
        [
            ai_tool_calls(search("query two")),
            ai_tool_calls(search("query three", call_id="s2")),
        ],
        {ORIGINAL_QUERY: [make_job(1)], "query two": [], "query three": [make_job(3)]},
        max_searches=2,
    )

    outcome = await agent.run(make_request())

    # Only one extra search fits a budget of 2; the next is refused.
    assert [r.query for r in service.requests] == [ORIGINAL_QUERY, "query two"]
    assert len(llm.calls) == 2
    assert "budget used up" in llm.calls[1][-1].content
    assert outcome.trace.stop_reason == JobSearchStopReason.BUDGET_EXHAUSTED
    # Attempt 2 returned nothing, so the first search is kept.
    assert outcome.trace.selected_attempt == 1


async def test_repeated_search_is_not_executed_twice():
    agent, llm, service = build(
        [
            ai_tool_calls(
                search(
                    ORIGINAL_QUERY.upper(),
                    locations=["Đà Nẵng"],
                    seniority_levels=["intern"],
                )
            ),
            ai_tool_calls(finish(1)),
        ],
        {ORIGINAL_QUERY: [make_job(1)]},
    )

    outcome = await agent.run(make_request())

    assert len(service.requests) == 1
    assert "same search as attempt 1" in llm.calls[1][-1].content
    assert outcome.trace.selected_attempt == 1


async def test_finish_with_unknown_attempt_is_rejected_then_corrected():
    agent, llm, _ = build(
        [ai_tool_calls(finish(7)), ai_tool_calls(finish(1, call_id="f2"))],
        {ORIGINAL_QUERY: [make_job(1)]},
    )

    outcome = await agent.run(make_request())

    assert "does not exist" in llm.calls[1][-1].content
    assert outcome.trace.stop_reason == JobSearchStopReason.AGENT_FINISHED
    assert outcome.trace.llm_calls == 2


async def test_failed_refinement_is_recorded_and_never_selected():
    agent, _, _ = build(
        [ai_tool_calls(search("broken")), ai_tool_calls(finish(2))],
        {ORIGINAL_QUERY: [make_job(1)], "broken": ConnectionError("db")},
    )

    outcome = await agent.run(make_request())

    assert outcome.trace.attempts[1].error == "ConnectionError"
    assert outcome.trace.selected_attempt == 1
    assert outcome.trace.decision_reason is None
    assert outcome.result.items[0].job.job_id == make_job(1).job_id


async def test_budget_of_one_skips_the_llm():
    agent, llm, _ = build([], {ORIGINAL_QUERY: [make_job(1)]}, max_searches=1)

    outcome = await agent.run(make_request())

    assert llm.calls == []
    assert outcome.trace.selected_attempt == 1


async def test_salary_filter_is_shown_and_can_be_removed():
    request = JobSearchRequest(
        query=ORIGINAL_QUERY,
        filters=JobSearchFilters(
            locations=["Đà Nẵng"],
            salary_min=5000,
            salary_currency="USD",
            salary_period="monthly",
        ),
    )
    found = [make_job(20, title="Embedded Software Intern")]
    agent, llm, service = build(
        [
            ai_tool_calls(search("Embedded intern", remove_salary_filter=True)),
            ai_tool_calls(finish(2, "Đã bỏ yêu cầu lương.")),
        ],
        {ORIGINAL_QUERY: [], "Embedded intern": found},
    )

    outcome = await agent.run(request)

    # The LLM sees the salary requirement it may have to relax.
    task = llm.calls[0][1].content
    assert '"salary_min": 5000.0' in task
    assert '"salary_currency": "USD"' in task
    refined = service.requests[1].filters
    assert refined.salary_min is None
    assert refined.salary_currency is None
    assert refined.salary_period is None
    # Other filters stay as the user gave them.
    assert refined.locations == ["Đà Nẵng"]
    assert outcome.trace.selected_attempt == 2


async def test_salary_filter_is_kept_unless_removed():
    request = JobSearchRequest(
        query=ORIGINAL_QUERY,
        filters=JobSearchFilters(
            salary_min=5000, salary_currency="USD", salary_period="monthly"
        ),
    )
    agent, _, service = build(
        [
            ai_tool_calls(search("Embedded intern", locations=[])),
            ai_tool_calls(finish(1)),
        ],
        {ORIGINAL_QUERY: [], "Embedded intern": []},
    )

    await agent.run(request)

    assert service.requests[1].filters.salary_min == 5000
    assert service.requests[1].filters.salary_currency == "USD"


class InferringSearchService(QuerySearchService):
    """Attempt 1 infers a skill filter from the CV, as the query analyzer does
    when inference is on; agent searches (infer_filters=False) infer nothing."""

    async def search(
        self, request: JobSearchRequest, *, context: Any = None
    ) -> JobSearchResult:
        result = await super().search(request, context=context)
        applied = request.filters
        if request.infer_filters:
            applied = applied.model_copy(update={"skills": ["Kubeflow"]})
        return result.model_copy(update={"applied_filters": applied})


async def test_agent_sees_inferred_filters_and_its_removal_sticks():
    found = [make_job(30, title="MLOps Engineer")]
    llm = ScriptedToolLLM(
        [
            ai_tool_calls(search("MLOps engineer", skills=[])),
            ai_tool_calls(finish(2, "Đã bỏ yêu cầu Kubeflow.")),
        ]
    )
    service = InferringSearchService({ORIGINAL_QUERY: [], "MLOps engineer": found})
    agent = JobSearchAgent(llm=llm, search_service=service)  # type: ignore[arg-type]

    outcome = await agent.run(make_request())

    # The inferred filter is visible to the LLM, so it can relax it.
    assert '"skills": ["Kubeflow"]' in llm.calls[0][1].content
    assert outcome.trace.attempts[0].filters.skills == ["Kubeflow"]
    refined = service.requests[1]
    assert refined.infer_filters is False
    assert refined.filters.skills == []
    # Applied filters the agent left alone carry over from attempt 1.
    assert refined.filters.locations == ["Đà Nẵng"]
    assert refined.filters.seniority_levels == [SeniorityLevel.INTERN]
    assert outcome.trace.attempts[1].filters.skills == []
    assert outcome.trace.selected_attempt == 2


async def test_inferred_filter_is_kept_when_the_agent_relaxes_another():
    llm = ScriptedToolLLM(
        [
            ai_tool_calls(search("MLOps engineer", locations=[])),
            ai_tool_calls(finish(1)),
        ]
    )
    service = InferringSearchService({ORIGINAL_QUERY: [], "MLOps engineer": []})
    agent = JobSearchAgent(llm=llm, search_service=service)  # type: ignore[arg-type]

    await agent.run(make_request())

    refined = service.requests[1]
    assert refined.filters.skills == ["Kubeflow"]
    assert refined.filters.locations == []

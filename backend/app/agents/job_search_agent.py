"""Job Search Agent: an observe -> decide -> act loop over the search engine.

Goal: job posts that serve the request (and the CV, when there is one).

The agent sits on top of the whole hybrid search (``HybridJobSearchService``,
which turns each request into a plan with ``JobSearchQueryAnalyzer``). It
observes the results of a search, and the LLM decides through tool calls
(``SearchJobs`` / ``FinishSearch``) whether to accept them or to run another
search with a rewritten query or relaxed filters, then which attempt the
user sees. Feedback from another agent or the user (``feedback``) is part of
what it judges the results against.

It also answers other agents: ``skill_demand`` tells the Career Advisor
Agent how many open jobs ask for each skill.

The loop is bounded (``max_searches``) and fails safe: if the LLM call fails or
misbehaves, the user still gets the results of the deterministic first search.
"""

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any, Protocol

from langchain_core.language_models import LanguageModelInput
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.runnables import Runnable
from pydantic import ValidationError

from app.core.agent_trace import fmt_args, short
from app.core.agent_trace import trace as agent_trace
from app.prompts.job_search_agent import (
    JOB_SEARCH_FEEDBACK_TEMPLATE,
    JOB_SEARCH_REACT_SYSTEM_PROMPT,
    JOB_SEARCH_REACT_TASK_TEMPLATE,
)
from app.schemas.job_search import JobSearchFilters, JobSearchRequest, JobSearchResult
from app.schemas.job_search_agent import (
    FinishSearch,
    JobSearchAgentTrace,
    JobSearchAttempt,
    JobSearchStopReason,
    SearchJobs,
)
from app.schemas.job_search_context import JobSearchContext
from app.schemas.recommendation import SkillDemand

LOGGER = logging.getLogger(__name__)
AGENT = "job_search_agent"

OBSERVATION_LIMIT = 8
OBSERVED_SKILLS_LIMIT = 6
TRACE_TITLES_LIMIT = 5
# Filters SearchJobs can set; salary can only be removed (remove_salary_filter).
FILTER_FIELDS = ("locations", "seniority_levels", "work_modes", "skills")
SALARY_FIELDS = ("salary_min", "salary_max", "salary_currency", "salary_period")
# Filters shown to the LLM: every constraint that can block a search.
DISPLAYED_FILTER_FIELDS = FILTER_FIELDS + SALARY_FIELDS


class JobSearchExecutor(Protocol):
    async def search(
        self, request: JobSearchRequest, *, context: JobSearchContext | None = None
    ) -> JobSearchResult: ...


async def skill_demand(
    search_service: JobSearchExecutor,
    skills: list[str],
    *,
    role: str | None = None,
    locations: list[str] | None = None,
) -> list[SkillDemand]:
    """How many open jobs ask for each skill: one filtered count per skill
    (the skill filter matches the job's skill list)."""

    async def count(skill: str) -> SkillDemand | None:
        query = (role or skill)[:200]
        request = JobSearchRequest(
            query=query,
            filters=JobSearchFilters(skills=[skill], locations=list(locations or [])),
            page=1,
            page_size=1,
            infer_filters=False,
        )
        try:
            result = await search_service.search(request)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.warning(
                "Skill demand count failed", extra={"error_type": type(exc).__name__}
            )
            return None
        return SkillDemand(skill=skill, jobs=result.total, query=query)

    unique = list(dict.fromkeys(skill.strip() for skill in skills if skill.strip()))[:5]
    results = await asyncio.gather(*(count(skill) for skill in unique))
    return [item for item in results if item is not None]


@dataclass(frozen=True)
class JobSearchAgentOutcome:
    result: JobSearchResult
    trace: JobSearchAgentTrace


@dataclass
class _AttemptRun:
    record: JobSearchAttempt
    request: JobSearchRequest
    result: JobSearchResult | None


class JobSearchAgent:
    def __init__(
        self,
        *,
        llm: BaseChatModel,
        search_service: JobSearchExecutor,
        max_searches: int = 3,
    ) -> None:
        if max_searches < 1:
            raise ValueError("max_searches must be at least 1.")

        self._llm: Runnable[LanguageModelInput, BaseMessage] = llm.bind_tools(
            [SearchJobs, FinishSearch]
        )
        self._search_service = search_service
        self._max_searches = max_searches

    async def run(
        self,
        request: JobSearchRequest,
        *,
        context: JobSearchContext | None = None,
        feedback: str | None = None,
    ) -> JobSearchAgentOutcome:
        """Search, observe, and decide whether to search again.

        ``feedback`` explains why an earlier search served the user poorly
        (from the Matching Agent, the Reviewer or the user's critique); the
        agent takes it into account when judging the new results.
        """
        agent_trace(
            AGENT,
            "LOOP > bắt đầu lượt (tối đa %d lần tìm) | query=%r filters=%s%s",
            self._max_searches,
            request.query,
            self._format_filters(request.filters),
            f" | phản hồi cần xét: {short(feedback)}" if feedback else "",
        )
        # Attempt 1 is the user's request, unchanged. A failure here propagates
        # exactly as it did before the agent existed.
        first_result = await self._search_service.search(request, context=context)
        runs = [self._record_run(1, request, first_result, rationale=None)]

        if self._max_searches == 1:
            return self._finish(runs, 1, None, JobSearchStopReason.BUDGET_EXHAUSTED, 0)

        messages: list[BaseMessage] = [
            SystemMessage(content=JOB_SEARCH_REACT_SYSTEM_PROMPT),
            HumanMessage(
                content=self._build_task(request, context, runs[0], feedback)
            ),
        ]
        llm_calls = 0

        # One decision per allowed search: the last decision must finish.
        while llm_calls < self._max_searches:
            try:
                response = await self._llm.ainvoke(messages)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOGGER.warning(
                    "Job search agent decision failed; using fallback attempt",
                    extra={"error_type": type(exc).__name__},
                )
                return self._fallback(runs, JobSearchStopReason.AGENT_ERROR, llm_calls)

            llm_calls += 1

            if not isinstance(response, AIMessage) or not response.tool_calls:
                agent_trace(
                    AGENT,
                    "LOOP     LLM không gọi tool nào; dùng luật chọn lần tìm",
                )
                return self._fallback(
                    runs, JobSearchStopReason.AGENT_STOPPED, llm_calls
                )

            messages.append(response)
            finish: FinishSearch | None = None

            for call in response.tool_calls:
                call_id = call.get("id") or ""
                name = call.get("name")
                args = call.get("args") or {}
                agent_trace(
                    AGENT,
                    "LOOP   quyết định %d/%d | LLM chọn %s %s",
                    llm_calls,
                    self._max_searches,
                    name,
                    fmt_args(args),
                )

                if name == FinishSearch.__name__:
                    try:
                        candidate = FinishSearch.model_validate(args)
                    except ValidationError:
                        content = "Invalid FinishSearch arguments."
                    else:
                        if candidate.attempt <= len(runs):
                            finish = candidate
                            content = "Finished."
                        else:
                            content = (
                                f"Attempt {candidate.attempt} does not exist; "
                                f"choose 1-{len(runs)}."
                            )
                elif name == SearchJobs.__name__:
                    content = await self._run_search_tool(
                        args, request=request, context=context, runs=runs
                    )
                else:
                    content = f"Unknown tool {name!r}."

                if name != SearchJobs.__name__:
                    agent_trace(AGENT, "LOOP     -> %s", short(content))
                messages.append(ToolMessage(content=content, tool_call_id=call_id))

            if finish is not None:
                return self._finish(
                    runs,
                    finish.attempt,
                    finish.reason,
                    JobSearchStopReason.AGENT_FINISHED,
                    llm_calls,
                )

        return self._fallback(runs, JobSearchStopReason.BUDGET_EXHAUSTED, llm_calls)

    async def _run_search_tool(
        self,
        args: dict[str, Any],
        *,
        request: JobSearchRequest,
        context: JobSearchContext | None,
        runs: list[_AttemptRun],
    ) -> str:
        if len(runs) >= self._max_searches:
            agent_trace(AGENT, "LOOP     -> hết lượt tìm, phải FinishSearch")
            return "Search budget used up. Call FinishSearch now."

        try:
            action = SearchJobs.model_validate(args)
            refined_request = self._build_refined_request(
                request, runs[0].record.filters, action
            )
        except (ValidationError, ValueError) as exc:
            agent_trace(AGENT, "LOOP     -> tham số SearchJobs sai (%s)", type(exc).__name__)
            return f"Invalid SearchJobs arguments: {exc.__class__.__name__}."

        for run in runs:
            if self._same_search(run.request, refined_request):
                agent_trace(
                    AGENT,
                    "LOOP     -> bị từ chối: trùng với lần tìm %d",
                    run.record.attempt,
                )
                return (
                    f"This is the same search as attempt {run.record.attempt}. "
                    "Change something else or call FinishSearch."
                )

        attempt_number = len(runs) + 1

        try:
            result = await self._search_service.search(refined_request, context=context)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.warning(
                "Job search agent attempt failed",
                extra={"attempt": attempt_number, "error_type": type(exc).__name__},
            )
            agent_trace(
                AGENT,
                "LOOP     -> lần tìm %d lỗi (%s)",
                attempt_number,
                type(exc).__name__,
            )
            runs.append(
                _AttemptRun(
                    record=JobSearchAttempt(
                        attempt=attempt_number,
                        query=refined_request.query,
                        filters=refined_request.filters,
                        rationale=action.rationale,
                        error=type(exc).__name__,
                    ),
                    request=refined_request,
                    result=None,
                )
            )
            return f"Attempt {attempt_number} failed ({type(exc).__name__})."

        run = self._record_run(
            attempt_number, refined_request, result, rationale=action.rationale
        )
        runs.append(run)

        remaining = self._max_searches - len(runs)
        suffix = (
            f"You may run {remaining} more search(es)."
            if remaining > 0
            else "Search budget used up. Call FinishSearch now."
        )
        return f"{self._format_observation(run)}\n\n{suffix}"

    @staticmethod
    def _build_refined_request(
        request: JobSearchRequest,
        base_filters: JobSearchFilters,
        action: SearchJobs,
    ) -> JobSearchRequest:
        """The agent's search: attempt 1's applied filters with its changes.

        Starting from the filters attempt 1 applied (the user's plus those
        inferred from the query or CV) and turning inference off makes the
        agent's filters final: a filter it removes is not inferred back, and
        one it keeps does not silently disappear.
        """
        filters = base_filters.model_dump()

        for field_name in FILTER_FIELDS:
            value = getattr(action, field_name)
            if value is not None:
                filters[field_name] = value

        if action.remove_salary_filter:
            for field_name in SALARY_FIELDS:
                filters[field_name] = None

        return JobSearchRequest(
            query=action.query,
            filters=JobSearchFilters.model_validate(filters),
            sort=request.sort,
            page=request.page,
            page_size=request.page_size,
            infer_filters=False,
        )

    @staticmethod
    def _same_search(left: JobSearchRequest, right: JobSearchRequest) -> bool:
        return (
            left.query.casefold() == right.query.casefold()
            and left.filters == right.filters
        )

    @staticmethod
    def _record_run(
        attempt: int,
        request: JobSearchRequest,
        result: JobSearchResult,
        *,
        rationale: str | None,
    ) -> _AttemptRun:
        agent_trace(
            AGENT,
            "LOOP     -> lần tìm %d: query=%r filters=%s => %d tin khớp, trả về %d%s%s",
            attempt,
            request.query,
            JobSearchAgent._format_filters(result.applied_filters or request.filters),
            result.total,
            len(result.items),
            f" | top: {short('; '.join(hit.job.title for hit in result.items[:3]), 160)}"
            if result.items
            else "",
            f" | lý do: {short(rationale, 160)}" if rationale else "",
        )
        return _AttemptRun(
            record=JobSearchAttempt(
                attempt=attempt,
                query=request.query,
                # What the engine applied, so the LLM sees inferred filters too.
                filters=result.applied_filters or request.filters,
                rationale=rationale,
                total=result.total,
                returned=len(result.items),
                top_titles=[
                    hit.job.title for hit in result.items[:TRACE_TITLES_LIMIT]
                ],
            ),
            request=request,
            result=result,
        )

    def _build_task(
        self,
        request: JobSearchRequest,
        context: JobSearchContext | None,
        first_run: _AttemptRun,
        feedback: str | None = None,
    ) -> str:
        candidate_context = (
            context.model_dump_json(exclude_none=True)
            if context is not None and context.has_professional_data
            else "{}"
        )

        task = JOB_SEARCH_REACT_TASK_TEMPLATE.format(
            query=request.query,
            filters=self._format_filters(request.filters),
            candidate_context=candidate_context,
            extra_searches=self._max_searches - 1,
            observation=self._format_observation(first_run),
        )
        if feedback:
            task = f"{task}\n\n{JOB_SEARCH_FEEDBACK_TEMPLATE.format(feedback=feedback)}"
        return task

    @staticmethod
    def _format_filters(filters: JobSearchFilters) -> str:
        active = {
            name: value
            for name in DISPLAYED_FILTER_FIELDS
            if (value := getattr(filters, name)) is not None and value != []
        }
        return json.dumps(active, ensure_ascii=False, default=str) if active else "{}"

    @classmethod
    def _format_observation(cls, run: _AttemptRun) -> str:
        record = run.record
        header = (
            f"Attempt {record.attempt}: query={record.query!r}, "
            f"filters={cls._format_filters(record.filters)}, "
            f"total matches={record.total}"
        )

        if run.result is None or not run.result.items:
            return f"{header}\nNo jobs returned."

        lines = [header]
        for index, hit in enumerate(run.result.items[:OBSERVATION_LIMIT], start=1):
            job = hit.job
            skills = ", ".join(job.skills[:OBSERVED_SKILLS_LIMIT]) or "n/a"
            lines.append(
                f"{index}. {job.title} | {job.company} | "
                f"{job.location or 'location n/a'} | "
                f"seniority={job.seniority_level.value} | "
                f"work_mode={job.work_mode.value} | skills: {skills} | "
                f"score={hit.score.final:.2f}"
            )
        return "\n".join(lines)

    def _fallback(
        self,
        runs: list[_AttemptRun],
        stop_reason: JobSearchStopReason,
        llm_calls: int,
    ) -> JobSearchAgentOutcome:
        # Without an explicit choice, keep the latest attempt that returned
        # jobs: the agent only searched again because it judged the earlier
        # results insufficient.
        selected = next(
            (
                run.record.attempt
                for run in reversed(runs)
                if run.result is not None and run.result.items
            ),
            1,
        )
        return self._finish(runs, selected, None, stop_reason, llm_calls)

    @staticmethod
    def _finish(
        runs: list[_AttemptRun],
        selected_attempt: int,
        reason: str | None,
        stop_reason: JobSearchStopReason,
        llm_calls: int,
    ) -> JobSearchAgentOutcome:
        selected = runs[selected_attempt - 1]

        if selected.result is None:
            # The chosen attempt failed; attempt 1 always has a result.
            selected = runs[0]
            reason = None

        trace = JobSearchAgentTrace(
            attempts=[run.record for run in runs],
            selected_attempt=selected.record.attempt,
            decision_reason=reason,
            stop_reason=stop_reason,
            llm_calls=llm_calls,
        )

        agent_trace(
            AGENT,
            "LOOP < kết thúc lượt: chọn lần tìm %d/%d (%s, %d lần gọi LLM)%s",
            trace.selected_attempt,
            len(runs),
            stop_reason.value,
            llm_calls,
            f" | lý do: {short(reason, 160)}" if reason else "",
        )
        LOGGER.info(
            "Job search agent completed",
            extra={
                "attempts": len(runs),
                "selected_attempt": trace.selected_attempt,
                "stop_reason": stop_reason.value,
                "llm_calls": llm_calls,
            },
        )

        assert selected.result is not None
        return JobSearchAgentOutcome(result=selected.result, trace=trace)

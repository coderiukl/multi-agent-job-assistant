import logging
from typing import Any

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import ValidationError

from app.core.config import Settings
from app.core.exceptions import ExternalServiceException
from app.normalizers.skills import get_skill_taxonomy
from app.prompts.job_search import JOB_SEARCH_QUERY_PROMPT
from app.schemas.job_search import (
    JobSearchFilters,
    JobSearchPlan,
    JobSearchRequest,
    JobSearchSort,
    JobSearchStrategy,
)
from app.schemas.job_search_context import JobSearchContext

LOGGER = logging.getLogger(__name__)


class JobSearchQueryAnalyzer:
    def __init__(self, *, llm: BaseChatModel, settings: Settings) -> None:
        self._structured_llm = llm.with_structured_output(
            JobSearchPlan,
            method=settings.llm_structured_output_method,
        )

    async def analyze(
        self, request: JobSearchRequest, context: JobSearchContext | None = None
    ) -> JobSearchPlan:

        candidate_context = (
            context.model_dump_json(exclude_none=True) if context is not None else "{}"
        )

        prompt_value = JOB_SEARCH_QUERY_PROMPT.invoke(
            {
                "query": request.query,
                "candidate_context": candidate_context,
                "filters": request.filters.model_dump_json(exclude_none=True),
                "sort": request.sort.value,
            }
        )

        for attempt in range(2):
            try:
                result: Any = await self._structured_llm.ainvoke(prompt_value)

                plan = (
                    result
                    if isinstance(result, JobSearchPlan)
                    else JobSearchPlan.model_validate(result)
                )

                return self._apply_request_constraints(
                    request=request,
                    plan=plan,
                )

            except (
                OutputParserException,
                ValidationError,
                TypeError,
                ValueError,
            ) as exc:
                if attempt == 0:
                    LOGGER.warning(
                        "Invalid structured job search plan; retrying",
                        extra={
                            "error_type": type(exc).__name__,
                        },
                    )
                    continue

                LOGGER.exception(
                    "Job search query analyzer returned invalid output",
                    extra={
                        "error_type": type(exc).__name__,
                    },
                )

                raise ExternalServiceException(
                    service="llm",
                    message="The job search query could not be analyzed.",
                ) from exc

            except Exception as exc:
                LOGGER.exception(
                    "Job search query analyzer request failed",
                    extra={
                        "error_type": type(exc).__name__,
                    },
                )

                raise ExternalServiceException(
                    service="llm",
                    message="The job search query analyzer is unavailable.",
                ) from exc

        raise ExternalServiceException(
            service="llm",
            message="The job search query could not be analyzed.",
        )

    @staticmethod
    def _apply_request_constraints(
        *, request: JobSearchRequest, plan: JobSearchPlan
    ) -> JobSearchPlan:
        explicit = request.filters
        # Without inference the plan may rewrite the query, not the filters.
        inferred = plan.filters if request.infer_filters else JobSearchFilters()

        # Canonical skill names ("reactjs" -> "React"); job categories the
        # planner put into the skill filter ("Sales") become keywords, as jobs
        # no longer list categories as skills.
        skill_filter, category_keywords = get_skill_taxonomy().normalize_query_skills(
            explicit.skills or inferred.skills
        )
        keywords = list(dict.fromkeys([*plan.keywords, *category_keywords]))[:50]

        filters = JobSearchFilters(
            locations=explicit.locations or inferred.locations,
            employment_types=(explicit.employment_types or inferred.employment_types),
            work_modes=explicit.work_modes or inferred.work_modes,
            seniority_levels=(explicit.seniority_levels or inferred.seniority_levels),
            skills=skill_filter,
            salary_min=(
                explicit.salary_min
                if explicit.salary_min is not None
                else inferred.salary_min
            ),
            salary_max=(
                explicit.salary_max
                if explicit.salary_max is not None
                else inferred.salary_max
            ),
            salary_currency=(explicit.salary_currency or inferred.salary_currency),
            salary_period=(explicit.salary_period or inferred.salary_period),
            posted_after=(explicit.posted_after or inferred.posted_after),
            include_expired=explicit.include_expired,
        )

        sort = plan.sort

        if request.sort != JobSearchSort.RELEVANCE:
            sort = request.sort

        return JobSearchPlan(
            original_query=request.query,
            semantic_query=plan.semantic_query,
            keywords=keywords,
            filters=filters,
            strategy=JobSearchStrategy.HYBRID,
            sort=sort,
            confidence=plan.confidence,
        )

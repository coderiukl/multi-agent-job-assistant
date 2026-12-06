"""Schemas for the agentic (ReAct) job search loop.

The tool-argument models (``SearchJobs`` / ``FinishSearch``) are bound to the
LLM as tools: their class names are the tool names and their docstrings and
field descriptions are what the model reads.
"""

from enum import StrEnum

from pydantic import BaseModel, Field

from app.schemas.job import JobSchema, SeniorityLevel, WorkMode
from app.schemas.job_search import JobSearchFilters


class SearchJobs(BaseModel):
    """Run one more hybrid job search with a rewritten query and/or adjusted
    filters. Use it only when the results you observed do not serve the
    user's request (no results, too few, or mostly off-target jobs)."""

    query: str = Field(
        min_length=1,
        max_length=500,
        description=(
            "Natural-language search query. No filter is inferred from it: "
            "set filters in the filter fields. Leave out any constraint you "
            "are relaxing, so it does not steer the ranking."
        ),
    )
    rationale: str = Field(
        min_length=1,
        max_length=300,
        description=(
            "One sentence: what was wrong with the previous results and what "
            "this search changes."
        ),
    )
    locations: list[str] | None = Field(
        default=None,
        description="Location filter. null keeps attempt 1's filter, [] removes it.",
    )
    seniority_levels: list[SeniorityLevel] | None = Field(
        default=None,
        description="Seniority filter. null keeps attempt 1's filter, [] removes it.",
    )
    work_modes: list[WorkMode] | None = Field(
        default=None,
        description="Work-mode filter. null keeps attempt 1's filter, [] removes it.",
    )
    skills: list[str] | None = Field(
        default=None,
        description="Skill filter. null keeps attempt 1's filter, [] removes it.",
    )
    remove_salary_filter: bool = Field(
        default=False,
        description=(
            "true removes the user's salary requirement (amount, currency and "
            "period), so postings that state no salary come back."
        ),
    )


class FinishSearch(BaseModel):
    """Stop searching and choose which attempt's results are shown to the
    user. Call it as soon as one attempt serves the request well enough."""

    attempt: int = Field(
        ge=1,
        description="Number of the attempt whose results should be shown.",
    )
    reason: str = Field(
        min_length=1,
        max_length=300,
        description=(
            "One short sentence in Vietnamese, addressed to the user, saying "
            "why these results were chosen (and, if attempt > 1, what was "
            "changed compared with the original search)."
        ),
    )


class JobSearchStopReason(StrEnum):
    # The agent called FinishSearch with a valid attempt.
    AGENT_FINISHED = "agent_finished"
    # The agent answered without calling any tool.
    AGENT_STOPPED = "agent_stopped"
    # The decision budget ran out before the agent finished.
    BUDGET_EXHAUSTED = "budget_exhausted"
    # The LLM call failed; the loop fell back to the deterministic result.
    AGENT_ERROR = "agent_error"


class JobSearchAttempt(JobSchema):
    attempt: int = Field(ge=1)
    query: str = Field(min_length=1, max_length=2_000)
    filters: JobSearchFilters = Field(default_factory=JobSearchFilters)
    # None for the first attempt, which runs the user's request unchanged.
    rationale: str | None = Field(default=None, max_length=300)
    total: int = Field(default=0, ge=0)
    returned: int = Field(default=0, ge=0)
    top_titles: list[str] = Field(default_factory=list, max_length=10)
    error: str | None = Field(default=None, max_length=300)


class JobSearchAgentTrace(JobSchema):
    attempts: list[JobSearchAttempt] = Field(min_length=1)
    selected_attempt: int = Field(ge=1)
    decision_reason: str | None = Field(default=None, max_length=300)
    stop_reason: JobSearchStopReason
    llm_calls: int = Field(ge=0)

    @property
    def refined(self) -> bool:
        """True when the agent chose results other than the original search."""
        return self.selected_attempt > 1

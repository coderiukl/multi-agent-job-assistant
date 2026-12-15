"""Builds the real multi-agent workflow around deterministic fakes.

The graph, the nodes, the seven agents and their decision loops are the
production code. Only the outside world is faked: the job store, the LLM
tools (match scorer, CV quality assessor, career plan writer, cover letter
drafter) and, when a test wants to script an agent's decisions, the agent's
tool-calling LLM.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from app.agents.career_advisor_agent import CareerAdvisorAgent
from app.agents.cover_letter_writer_agent import CoverLetterWriterAgent
from app.agents.cv_agent import CVAgent
from app.agents.matching_agent import MatchingAgent
from app.agents.orchestrator_agent import OrchestratorAgent
from app.agents.reviewer_agent import ReviewerAgent
from app.graphs.recommendation import (
    RECURSION_LIMIT,
    RecommendationNodes,
    build_recommendation_graph,
)
from app.schemas.agent_protocol import MessageKind
from app.schemas.cover_letter import CoverLetterResult
from app.schemas.job_search import JobSearchResult, JobSearchStrategy
from app.schemas.recommendation import (
    FinalRecommendation,
    PipelineAgent,
    PipelineMessage,
    RecommendationRunData,
    RecommendationRunStatus,
    SalaryBand,
)
from app.tools.answer_composer import AnswerComposer
from app.tools.candidate_profiler import CandidateProfiler
from app.tools.jd_parser import JDParser
from app.tools.market_insights import LevelCount, MonthCount, SalaryRows
from tests.conftest import (
    FakeCareerAdviceService,
    FakeCoverLetterService,
    FakeCVAnalysisService,
    FakeCVRepository,
    FakeJobMatchingService,
    ScriptedToolLLM,
    make_cv_profile,
    make_job,
    make_search_result,
)

CV_ID = "a" * 32
RECOMMEND = "Gợi ý việc phù hợp với CV của mình"

RICH_DESCRIPTION = (
    "Yêu cầu: Python, FastAPI, PostgreSQL, Docker.\n"
    "- At least 1 year of experience building REST APIs.\n"
    "- Bachelor degree in Computer Science or a related field.\n"
    "- Experience with projects on GitHub and CI/CD pipelines.\n"
    "- English communication skills.\n"
    "Benefits: competitive salary, flexible hours and an annual bonus."
)

PASTED_JD = (
    "Mô tả công việc: phát triển và vận hành các dịch vụ backend cho nền tảng "
    "thương mại điện tử, phối hợp với đội frontend và đội dữ liệu.\n"
    + RICH_DESCRIPTION
)


def rich_job(index: int, title: str = "Python Backend Developer", skills=None):
    return make_job(
        index,
        title=f"{title} {index}",
        description=RICH_DESCRIPTION,
        skills=skills or ["Python", "FastAPI", "PostgreSQL", "Docker"],
    )


def thin_job(index: int):
    return make_job(index, title=f"Developer {index}", description="Join us.", skills=[])


# --------------------------------------------------------------------------
# The outside world
# --------------------------------------------------------------------------
class JobStore:
    """Job search service. Each search returns the next scripted job list
    (the last one repeats). A count request (one skill filter, one result
    per page, as the Job Search Agent sends for market demand) returns the
    number of open jobs in ``demand``."""

    def __init__(self, *rounds: list[Any], demand: dict[str, int] | None = None) -> None:
        self.rounds = list(rounds) or [[rich_job(i) for i in range(3)]]
        self.demand = {key.casefold(): value for key, value in (demand or {}).items()}
        self.requests: list[Any] = []
        self.demand_requests: list[Any] = []

    async def search(self, request: Any, *, context: Any = None) -> JobSearchResult:
        skills = list(request.filters.skills or [])
        if request.page_size == 1 and len(skills) == 1:
            self.demand_requests.append(request)
            return JobSearchResult(
                query=request.query,
                strategy=JobSearchStrategy.HYBRID,
                total=self.demand.get(skills[0].casefold(), 0),
                page=1,
                page_size=1,
                retrieved_count=0,
                has_more=False,
                items=[],
            )
        self.requests.append(request)
        jobs = self.rounds[min(len(self.requests), len(self.rounds)) - 1]
        return make_search_result(jobs, query=request.query)


class FlakyMatching(FakeJobMatchingService):
    """A scorer whose first call for the jobs in ``fail_once`` fails."""

    def __init__(self) -> None:
        super().__init__()
        self.fail_once: set[str | None] = set()

    async def match(self, matching_input: Any, *, feedback: str | None = None):
        job_id = matching_input.job.job_id
        if job_id in self.fail_once:
            self.fail_once.discard(job_id)
            self.failures.add(job_id)
            try:
                return await super().match(matching_input, feedback=feedback)
            finally:
                self.failures.discard(job_id)
        return await super().match(matching_input, feedback=feedback)


class EvidenceAwareMatching(FakeJobMatchingService):
    """``rescored`` applies only when the feedback carries evidence the CV
    Agent confirmed, not to a plain critique note."""

    evidence_marker = "CV Agent xác nhận"


class FlaggedLetters(FakeCoverLetterService):
    """The first draft cites a claim the CV does not hold; later drafts don't."""

    def __init__(self, claim: str = "5 năm Kubernetes tại Google") -> None:
        super().__init__()
        self.claim = claim

    async def generate(self, letter_input: Any) -> CoverLetterResult:
        letter = await super().generate(letter_input)
        if len(self.inputs) > 1:
            return letter
        return letter.model_copy(
            update={
                "grounding_warnings": [
                    f"Claim not found in the CV and removed from the evidence: {self.claim}"
                ]
            }
        )


class FailingOnceCareerAdvice(FakeCareerAdviceService):
    async def advise(self, advice_input: Any):
        if not self.inputs:
            self.inputs.append(advice_input)
            raise RuntimeError("planner down")
        return await super().advise(advice_input)


class ScoredCVAnalysis(FakeCVAnalysisService):
    """CV reviews with scripted overall scores (the last one repeats)."""

    def __init__(self, *scores: float) -> None:
        super().__init__()
        self.scores = list(scores) or [76.0]

    async def analyze(self, analysis_input: Any):
        result = await super().analyze(analysis_input)
        score = self.scores[min(len(self.inputs), len(self.scores)) - 1]
        return result.model_copy(update={"overall_score": score})


@dataclass
class RoleMarket:
    """What the job store holds for one role (title keyword)."""

    levels: list[LevelCount] = field(default_factory=list)
    salary: SalaryRows = field(default_factory=lambda: SalaryRows(bands=[], stated=0))
    months: list[MonthCount] = field(default_factory=list)


def growing_role_market(skills: Sequence[str] = ("Python", "Spark", "Airflow")) -> RoleMarket:
    """A role whose share of posts rises over five months (1.0% -> 1.6%)."""
    first, second, third = (list(skills) + ["SQL", "AWS", "Docker"])[:3]
    return RoleMarket(
        levels=[
            LevelCount("junior", 2, [("SQL", 2)]),
            LevelCount("middle", 20, [(first, 15), ("SQL", 12)]),
            LevelCount("senior", 40, [(first, 30), (second, 22), (third, 15)]),
            LevelCount("unknown", 51, [("SQL", 10)]),
        ],
        salary=SalaryRows(
            bands=[
                SalaryBand(
                    level="all", currency="USD", period="annual",
                    jobs=18, p25=130_000, median=144_000, p75=162_000,
                ),
                SalaryBand(
                    level="senior", currency="USD", period="annual",
                    jobs=11, p25=130_000, median=140_000, p75=150_000,
                ),
                SalaryBand(
                    level="all", currency="VND", period="monthly",
                    jobs=3, p25=20_000_000, median=25_000_000, p75=30_000_000,
                ),
            ],
            stated=27,
        ),
        months=[
            MonthCount("2026-07", 1, 2),  # too few posts that month: left out
            MonthCount("2026-08", 40, 4000),
            MonthCount("2026-09", 10, 1000),
            MonthCount("2026-10", 30, 3800),
            MonthCount("2026-11", 18, 1100),
            MonthCount("2026-12", 14, 900),
        ],
    )


class FakeMarketStats:
    """In-memory counts for the Career Advisor's market tools. A role
    matches when one of the title regexes matches its keyword."""

    def __init__(self, roles: dict[str, RoleMarket] | None = None, *, fail: bool = False):
        self.roles = roles or {}
        self.fail = fail
        self.calls: list[tuple[str, list[str]]] = []

    def _role(self, kind: str, patterns: Sequence[str]) -> RoleMarket | None:
        self.calls.append((kind, list(patterns)))
        if self.fail:
            raise RuntimeError("database down")
        for pattern in patterns:
            regex = re.compile(pattern.replace("[:alnum:]", "0-9A-Za-z"), re.IGNORECASE)
            for keyword, market in self.roles.items():
                if regex.search(keyword):
                    return market
        return None

    async def level_counts(self, patterns: Sequence[str]) -> list[LevelCount]:
        market = self._role("levels", patterns)
        return list(market.levels) if market else []

    async def salary_bands(self, patterns: Sequence[str], *, min_jobs: int) -> SalaryRows:
        market = self._role("salary", patterns)
        if market is None:
            return SalaryRows(bands=[], stated=0)
        bands = [band for band in market.salary.bands if band.jobs >= min_jobs]
        return SalaryRows(bands=bands, stated=market.salary.stated)

    async def monthly_counts(
        self, patterns: Sequence[str], *, since: datetime
    ) -> list[MonthCount]:
        market = self._role("trend", patterns)
        if market is not None:
            return list(market.months)
        months = growing_role_market().months
        return [MonthCount(item.month, 0, item.total) for item in months]


class FakeReparser:
    def __init__(self, profile: Any = None) -> None:
        self.profile = profile
        self.calls: list[str | None] = []

    async def reparse(self, cv_id: str, *, feedback: str | None):
        self.calls.append(feedback)
        return self.profile


class ToolLLM(ScriptedToolLLM):
    """Tool-calling LLM for an agent's decisions. Structured output (the
    Orchestrator's request analysis) is not scripted, so the Orchestrator
    analyses requests with its rules and only its decisions use this LLM."""

    def with_structured_output(self, schema: Any, **_: Any) -> Any:
        return _Unavailable()


class _Unavailable:
    async def ainvoke(self, *_: Any, **__: Any) -> Any:
        raise RuntimeError("structured output is not scripted")


# --------------------------------------------------------------------------
# The workflow
# --------------------------------------------------------------------------
class Workflow:
    def __init__(
        self,
        *,
        store: JobStore | None = None,
        profile: Any = None,
        matching: FakeJobMatchingService | None = None,
        cv_analysis: FakeCVAnalysisService | None = None,
        career_advice: FakeCareerAdviceService | None = None,
        cover_letter: FakeCoverLetterService | None = None,
        reparser: FakeReparser | None = None,
        orchestrator_llm: Any = None,
        cv_llm: Any = None,
        matching_llm: Any = None,
        career_llm: Any = None,
        letter_llm: Any = None,
        reviewer_llm: Any = None,
        market: Any = None,
        orchestrator_mode: str = "llm",
        max_peer_requests: int = 1,
        orchestrator_max_steps: int = 30,
        **options: Any,
    ) -> None:
        self.cv_repository = FakeCVRepository()
        self.cv_repository.profiles[CV_ID] = profile or make_cv_profile()
        self.store = store or JobStore()
        self.matching = matching or EvidenceAwareMatching()
        self.cv_analysis = cv_analysis or FakeCVAnalysisService()
        self.career_advice = career_advice or FakeCareerAdviceService()
        self.cover_letter = cover_letter or FakeCoverLetterService()
        self.reparser = reparser
        self.orchestrator = OrchestratorAgent(
            llm=orchestrator_llm,
            mode=orchestrator_mode,  # type: ignore[arg-type]
            max_peer_requests=max_peer_requests,
            max_steps=orchestrator_max_steps,
        )
        self.nodes = RecommendationNodes(
            cv_agent=CVAgent(
                cv_repository=self.cv_repository,
                profiler=CandidateProfiler(llm=None),
                llm=cv_llm,
                analyzer=self.cv_analysis,
                reparser=reparser,
            ),
            job_search_service=self.store,
            matching_agent=MatchingAgent(
                scorer=self.matching, llm=matching_llm, scoring_timeout_seconds=5.0
            ),
            reviewer=ReviewerAgent(llm=reviewer_llm),
            composer=AnswerComposer(llm=None),
            orchestrator=self.orchestrator,
            career_advisor=CareerAdvisorAgent(
                planner=self.career_advice, llm=career_llm, market=market
            ),
            cover_letter_writer=CoverLetterWriterAgent(
                drafter=self.cover_letter, llm=letter_llm
            ),
            jd_parser=JDParser(),
            **options,
        )
        self.graph = build_recommendation_graph(self.nodes)

    async def run(
        self,
        message: str = RECOMMEND,
        *,
        cv_id: str | None = CV_ID,
        after: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """One user message. ``after``: the state of the previous message of
        the same conversation (its answer becomes the context)."""
        previous: FinalRecommendation | None = (
            after["final_recommendation"] if after is not None else None
        )
        return await self.graph.ainvoke(
            {
                "run_id": "test",
                "request": message,
                "cv_id": cv_id,
                "history": [],
                "previous_jobs": previous.job_postings if previous else [],
                "previous_result": previous,
            },
            config={"recursion_limit": RECURSION_LIMIT},
        )


# --------------------------------------------------------------------------
# Reading the message log
# --------------------------------------------------------------------------
def flow(state: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(m.sender.value, m.receiver.value, m.kind.value) for m in state["messages"]]


def find(
    state: dict[str, Any],
    *,
    sender: PipelineAgent | None = None,
    receiver: PipelineAgent | None = None,
    kind: MessageKind | None = None,
) -> list[PipelineMessage]:
    return [
        m
        for m in state["messages"]
        if (sender is None or m.sender == sender)
        and (receiver is None or m.receiver == receiver)
        and (kind is None or m.kind == kind)
    ]


def one(state: dict[str, Any], **filters: Any) -> PipelineMessage:
    found = find(state, **filters)
    assert len(found) == 1, (filters, flow(state))
    return found[0]


def workers_that_ran(state: dict[str, Any]) -> list[PipelineAgent]:
    ran = {
        m.sender
        for m in state["messages"]
        if m.kind in {MessageKind.RESULT, MessageKind.FEEDBACK}
        and m.sender not in {PipelineAgent.USER, PipelineAgent.ORCHESTRATOR}
    }
    order = [
        PipelineAgent.CV,
        PipelineAgent.JOB_SEARCH,
        PipelineAgent.MATCHING,
        PipelineAgent.CAREER_ADVISOR,
        PipelineAgent.COVER_LETTER_WRITER,
        PipelineAgent.REVIEWER,
    ]
    return [agent for agent in order if agent in ran]


def contains_in_order(
    actual: Sequence[tuple[str, str, str]], expected: Sequence[tuple[str, str, str]]
) -> bool:
    """``expected`` appears in ``actual`` in this order (not necessarily
    adjacent)."""
    position = 0
    for item in actual:
        if position < len(expected) and item == expected[position]:
            position += 1
    return position == len(expected)


# --------------------------------------------------------------------------
# Run service helpers
# --------------------------------------------------------------------------
class MemoryRunRepository:
    def __init__(self) -> None:
        self.runs: dict[UUID, tuple[UUID, RecommendationRunData]] = {}

    async def save(self, *, user_id: UUID, run: RecommendationRunData) -> None:
        self.runs[run.run_id] = (user_id, run)

    async def get(self, run_id: UUID):
        from app.repositories.recommendation_run import StoredRecommendationRun

        item = self.runs.get(run_id)
        return StoredRecommendationRun(user_id=item[0], run=item[1]) if item else None

    async def list_for_user(self, user_id: UUID):
        return [run for owner, run in self.runs.values() if owner == user_id]

    async def delete_for_cv(self, *, user_id: UUID, cv_id: str) -> None:
        for run_id, (owner, run) in list(self.runs.items()):
            if owner == user_id and run.cv_id == cv_id:
                del self.runs[run_id]

    async def delete_thread(self, *, user_id: UUID, thread_id: UUID) -> None:
        for run_id, (owner, run) in list(self.runs.items()):
            if owner == user_id and run.conversation_id == thread_id:
                del self.runs[run_id]


async def wait_for(service: Any, user: UUID, run_id: UUID) -> RecommendationRunData:
    for _ in range(500):
        run = await service.get(user_id=user, run_id=run_id)
        if run.status not in {
            RecommendationRunStatus.QUEUED,
            RecommendationRunStatus.RUNNING,
        }:
            return run
        await asyncio.sleep(0.01)
    raise AssertionError("the run did not finish")

"""Shared test fixtures for the Multi-Agent Job Assistant backend.

Safety rules enforced here (see TEST_PLAN.md):
* Environment variables are overridden *before* any ``app`` import so the
  real ``backend/.env`` can never route tests to the real PostgreSQL, Qdrant
  or paid LLM endpoints. Every external URL points at a closed local port.
* LLM, embedding, vector and repository dependencies are replaced by
  deterministic in-memory fakes.
"""

from __future__ import annotations

import os

# --------------------------------------------------------------------------
# Environment isolation (must run before importing ``app``)
# --------------------------------------------------------------------------
_SAFE_ENV = {
    "ENVIRONMENT": "testing",
    "APP_DEBUG": "false",
    "LOG_LEVEL": "WARNING",
    "LOG_FORMAT": "console",
    "LLM_PROVIDER": "9router",
    "LLM_MODEL": "test-model",
    "NINE_ROUTER_API_KEY": "test-key-not-real",
    # Port 9 (discard) on loopback: any accidental LLM call fails fast.
    "NINE_ROUTER_BASE_URL": "http://127.0.0.1:9/v1",
    "OPENAI_API_KEY": "",
    "LANGSMITH_TRACING": "false",
    "LANGCHAIN_TRACING_V2": "false",
    "LANGSMITH_API_KEY": "",
    "QDRANT_URL": "http://127.0.0.1:9",
    "JOB_STORAGE_BACKEND": "postgres",
    "JOB_DATABASE_URL": os.environ.get(
        "TEST_DATABASE_URL",
        "postgresql+asyncpg://nobody:nobody@127.0.0.1:9/not_a_database",
    ),
    "AUTH_JWT_SECRET": "test-secret-for-unit-tests-only-0123456789abcdef",
    "AUTH_JWT_ISSUER": "multi-agent-job-assistant",
    "AUTH_JWT_AUDIENCE": "job-assistant-api",
    "BACKEND_CORS_ORIGINS": '["http://localhost:5173"]',
}
os.environ.update(_SAFE_ENV)

import hashlib  # noqa: E402
import tempfile  # noqa: E402
from datetime import UTC, datetime, timedelta  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402
from uuid import UUID  # noqa: E402

_TMP_STORAGE = Path(tempfile.mkdtemp(prefix="jobassist-tests-"))
os.environ["STORAGE_DIR"] = str(_TMP_STORAGE)
os.environ["UPLOAD_DIR"] = str(_TMP_STORAGE / "uploads")
os.environ["EMBEDDING_CACHE_DIR"] = str(_TMP_STORAGE / "models")

import pytest  # noqa: E402

from app.core.config import get_settings  # noqa: E402

get_settings.cache_clear()

from app.core.exceptions import AppException, ResourceNotFoundException  # noqa: E402
from app.normalizers.job import JobNormalizer  # noqa: E402
from app.schemas.career_advice import CareerAdviceResult  # noqa: E402
from app.schemas.cover_letter import CoverLetterResult  # noqa: E402
from app.schemas.cv_analysis import (  # noqa: E402
    CVAnalysisBreakdown,
    CVAnalysisResult,
    CVQualityLevel,
)
from app.schemas.cv_profile import (  # noqa: E402
    CVProfile,
    Education,
    Language,
    PersonalInformation,
    Project,
    WorkExperience,
)
from app.schemas.job import JobCandidate, NormalizedJob, SeniorityLevel  # noqa: E402
from app.schemas.job_matching import (  # noqa: E402
    JobMatchingBreakDown,
    JobMatchingResult,
    MatchDimension,
    MatchEvidence,
    MatchRecommendation,
    MatchStatus,
)
from app.schemas.job_search import (  # noqa: E402
    JobSearchHit,
    JobSearchResult,
    JobSearchScore,
    JobSearchStrategy,
)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "live: read-only smoke tests against an already running local stack "
        "(requires LIVE_BACKEND_URL).",
    )
    config.addinivalue_line(
        "markers",
        "known_bug(id): test documents a confirmed defect listed in BUG_REPORT.md",
    )


# --------------------------------------------------------------------------
# Domain factories
# --------------------------------------------------------------------------
def make_cv_profile(**overrides: Any) -> CVProfile:
    data: dict[str, Any] = {
        "personal_information": PersonalInformation(
            full_name="Nguyen Van Test",
            email="candidate@example.com",
            phone="+84 900 000 000",
            location="Ho Chi Minh",
            linkedin_url=None,
            github_url="https://github.com/example",
            portfolio_url=None,
        ),
        "professional_summary": "Backend developer focused on Python APIs.",
        "skills": ["Python", "FastAPI", "PostgreSQL", "Docker"],
        "work_experiences": [
            WorkExperience(
                job_title="Backend Developer",
                company="Example Co",
                location="Ho Chi Minh",
                start_date="01/2022",
                end_date="01/2024",
                is_current=False,
                responsibilities=["Built REST APIs with FastAPI"],
                achievements=["Reduced latency by 30%"],
            )
        ],
        "educations": [
            Education(
                institution="HCMUS",
                degree="Bachelor",
                field_of_study="Computer Science",
                start_date="2018",
                end_date="2022",
                description=None,
            )
        ],
        "projects": [
            Project(
                name="Job Crawler",
                description="Async crawler",
                technologies=["Python", "Airflow"],
                url=None,
            )
        ],
        "certifications": [],
        "languages": [Language(name="English", proficiency="IELTS 6.5")],
    }
    data.update(overrides)
    return CVProfile(**data)


def make_job(
    index: int = 0,
    *,
    title: str = "Python Backend Intern",
    company: str = "Acme",
    description: str = "Build APIs with Python and FastAPI.",
    skills: list[str] | None = None,
    location: str | None = "Ho Chi Minh",
    seniority: SeniorityLevel = SeniorityLevel.INTERN,
    source: str = "test",
    posted_days_ago: float | None = 1,
    **extra: Any,
) -> NormalizedJob:
    posted_at = (
        datetime.now(UTC) - timedelta(days=posted_days_ago)
        if posted_days_ago is not None
        else None
    )
    candidate = JobCandidate(
        title=title,
        company=company,
        description=description,
        location=location,
        seniority_level=seniority,
        skills=skills if skills is not None else ["Python", "FastAPI"],
        source=source,
        source_job_id=f"job-{index}",
        source_url=f"https://jobs.example.com/{source}/{index}",
        posted_at=posted_at,
        **extra,
    )
    return JobNormalizer().normalize(candidate)


def make_hit(job: NormalizedJob, final: float = 0.8) -> JobSearchHit:
    return JobSearchHit(
        job=job,
        score=JobSearchScore(semantic=final, keyword=0.5, filter_match=1.0,
                             freshness=1.0, final=final),
        matched_terms=["Python"],
        reasons=["test"],
    )


def make_search_result(jobs: list[NormalizedJob], query: str = "python") -> JobSearchResult:
    return JobSearchResult(
        query=query,
        strategy=JobSearchStrategy.HYBRID,
        total=len(jobs),
        page=1,
        page_size=10,
        retrieved_count=len(jobs),
        has_more=False,
        items=[make_hit(job) for job in jobs],
    )


def make_match_result(
    score: float = 75.0,
    job_id: str | None = None,
    *,
    missing: list[str] | None = None,
) -> JobMatchingResult:
    if score >= 85:
        recommendation = MatchRecommendation.STRONG_MATCH
    elif score >= 70:
        recommendation = MatchRecommendation.GOOD_MATCH
    elif score >= 50:
        recommendation = MatchRecommendation.PARTIAL_MATCH
    else:
        recommendation = MatchRecommendation.LOW_MATCH
    return JobMatchingResult(
        breakdown=JobMatchingBreakDown(
            technical_skills=0, experience=0, education=0, projects=0,
            language_and_certifications=0,
        ),
        strengths=["Python"],
        gaps=list(missing) if missing else ["Kubernetes"],
        evidence=[
            MatchEvidence(
                dimension=MatchDimension.TECHNICAL_SKILLS,
                requirement_id="req_" + hashlib.sha256(requirement.encode()).hexdigest()[:16],
                requirement=requirement,
                status=MatchStatus.MISSING,
                explanation=f"CV không thể hiện {requirement}.",
            )
            for requirement in missing or []
        ],
        summary=f"Fake match {score}",
        confidence=0.8,
        job_id=job_id,
        overall_score=score,
        recommendation=recommendation,
        model_confidence=0.8,
    )


# --------------------------------------------------------------------------
# Fake tools and services the agents call
# --------------------------------------------------------------------------
class FakeCVRepository:
    def __init__(self) -> None:
        self.profiles: dict[str, CVProfile] = {}

    async def get(self, cv_id: str) -> CVProfile | None:
        return self.profiles.get(cv_id)

    async def save(self, cv_id: str, profile: CVProfile) -> None:
        self.profiles[cv_id] = profile

    async def delete(self, cv_id: str) -> None:
        self.profiles.pop(cv_id, None)


class FakeCVAnalysisService:
    def __init__(self) -> None:
        self.inputs: list[Any] = []

    async def analyze(self, analysis_input: Any) -> CVAnalysisResult:
        self.inputs.append(analysis_input)
        return CVAnalysisResult(
            breakdown=CVAnalysisBreakdown(
                completeness=80, professional_summary=70, skills=80,
                work_experience=75, projects=70, education_and_credentials=80,
            ),
            summary="CV khá tốt.",
            confidence=0.8,
            overall_score=76.0,
            quality_level=CVQualityLevel.GOOD,
        )


class FakeCareerAdviceService:
    def __init__(self) -> None:
        self.inputs: list[Any] = []

    async def advise(self, advice_input: Any) -> CareerAdviceResult:
        self.inputs.append(advice_input)
        return CareerAdviceResult(
            career_goal="Backend Developer",
            summary="Học thêm Docker và Kubernetes.",
            confidence=0.7,
            is_personalized=advice_input.cv_profile is not None,
            model_confidence=0.7,
        )


class FakeCoverLetterService:
    def __init__(self) -> None:
        self.inputs: list[Any] = []

    async def generate(self, letter_input: Any) -> CoverLetterResult:
        self.inputs.append(letter_input)
        body = f"Tôi muốn ứng tuyển vị trí {letter_input.job.title or 'này'}."
        return CoverLetterResult(
            language="vi",
            tone="professional",
            subject="Ứng tuyển",
            salutation="Kính gửi",
            opening_paragraph="Xin chào.",
            body_paragraphs=[body],
            closing_paragraph="Cảm ơn.",
            complimentary_close="Trân trọng",
            signature_name="Nguyen Van Test",
            confidence=0.8,
            full_text=f"Xin chào. {body} Cảm ơn.",
            word_count=10,
        )


class FakeJobSearchService:
    def __init__(self, jobs: list[NormalizedJob] | None = None) -> None:
        self.jobs = jobs if jobs is not None else [make_job(i) for i in range(3)]
        self.requests: list[Any] = []

    async def search(self, request: Any, *, context: Any = None) -> JobSearchResult:
        self.requests.append((request, context))
        return make_search_result(self.jobs, query=request.query)


class FakeJobMatchingService:
    """JobMatchScorer stand-in. ``scores`` / ``missing`` are per job id;
    ``rescored`` is the score a job gets when scored again with feedback
    (only feedback containing ``evidence_marker``, when it is set)."""

    evidence_marker: str | None = None

    def __init__(self) -> None:
        self.inputs: list[Any] = []
        self.feedback: list[tuple[str | None, str]] = []
        self.scores: dict[str | None, float] = {}
        self.rescored: dict[str | None, float] = {}
        self.missing: dict[str | None, list[str]] = {}
        self.failures: set[str | None] = set()
        self.delay_for: dict[str | None, float] = {}

    async def match(
        self, matching_input: Any, *, feedback: str | None = None
    ) -> JobMatchingResult:
        import asyncio

        self.inputs.append(matching_input)
        job_id = matching_input.job.job_id
        if feedback is not None:
            self.feedback.append((job_id, feedback))
        if job_id in self.delay_for:
            await asyncio.sleep(self.delay_for[job_id])
        if job_id in self.failures:
            raise AppException(status_code=502, code="INVALID_STRUCTURED_OUTPUT",
                               message="fake failure")
        score = self.scores.get(job_id, 72.0)
        missing = self.missing.get(job_id)
        if (
            feedback is not None
            and job_id in self.rescored
            and (self.evidence_marker is None or self.evidence_marker in feedback)
        ):
            # Scored again with the evidence: the requirement is met now.
            score, missing = self.rescored[job_id], None
        return make_match_result(score, job_id=job_id, missing=missing)


class ScriptedToolLLM:
    """Tool-calling chat model stand-in that replays scripted responses.

    A response that is an exception is raised instead of returned.
    """

    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[list[Any]] = []
        self.bound_tools: list[Any] = []

    def bind_tools(self, tools: list[Any], **_: Any) -> ScriptedToolLLM:
        self.bound_tools = list(tools)
        return self

    async def ainvoke(self, messages: list[Any], *_: Any, **__: Any) -> Any:
        self.calls.append(list(messages))
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def tool_call(name: str, call_id: str = "call-1", **args: Any) -> dict[str, Any]:
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


def ai_tool_calls(*calls: dict[str, Any]) -> Any:
    from langchain_core.messages import AIMessage

    return AIMessage(content="", tool_calls=list(calls))


# --------------------------------------------------------------------------
# In-memory replacements for PostgreSQL-backed authorization repositories
# --------------------------------------------------------------------------
class InMemoryOwnership:
    def __init__(self) -> None:
        self.cvs: dict[str, UUID] = {}

    async def require_cv(self, *, cv_id: str, user_id: UUID) -> None:
        if self.cvs.get(cv_id) != user_id:
            raise ResourceNotFoundException(resource="CV", identifier=cv_id)



def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()

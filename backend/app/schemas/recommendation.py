"""Schemas of the multi-agent job assistant workflow.

The user writes a message (and may attach a CV); the system answers it with
one complete result. Seven agents produce the answer::

    User message (+ CV) -> Orchestrator: analyse the request, plan the agents
        -> CV Agent -> Job Search -> Matching -> Career Advisor
        -> Cover Letter Writer -> Reviewer   (only the agents the request needs)
    Reviewer: quality ok?  yes -> Orchestrator writes the answer -> user
                           no  -> CV Agent / Job Search / Matching /
                                  Cover Letter Writer, with feedback

Each agent decides its own next action with an LLM tool call (see
``app.agents.base``). Besides reporting to the Orchestrator, agents ask each
other questions while they work (``query`` / ``answer``), ask another agent
to redo its work (``feedback``) and answer the user's objections to an
earlier result (``critique``). All of it goes to one shared message log
(``PipelineMessage``), which is also the run's trace.
"""

import hashlib
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.agent_protocol import DecisionSource, MessageKind, ReportStatus
from app.schemas.career_advice import AdvicePriority, CareerAdviceResult
from app.schemas.cover_letter import CoverLetterResult
from app.schemas.cv_analysis import CVAnalysisResult
from app.schemas.job import NormalizedJob, SeniorityLevel, WorkMode
from app.schemas.job_matching import (
    JobMatchingBreakDown,
    JobMatchingResult,
    JobMatchTarget,
    MatchDimension,
    MatchRecommendation,
)


def utc_now() -> datetime:
    return datetime.now(UTC)


class RecommendationSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------
# Agents and their messages
# --------------------------------------------------------------------------
class PipelineAgent(StrEnum):
    ORCHESTRATOR = "orchestrator_agent"
    CV = "cv_agent"
    JOB_SEARCH = "job_search_agent"
    MATCHING = "matching_agent"
    CAREER_ADVISOR = "career_advisor_agent"
    COVER_LETTER_WRITER = "cover_letter_agent"
    REVIEWER = "reviewer_agent"
    USER = "user"


# The order the Orchestrator follows by default; a plan is a subset of these.
PIPELINE_STEPS: tuple[PipelineAgent, ...] = (
    PipelineAgent.CV,
    PipelineAgent.JOB_SEARCH,
    PipelineAgent.MATCHING,
    PipelineAgent.CAREER_ADVISOR,
    PipelineAgent.COVER_LETTER_WRITER,
    PipelineAgent.REVIEWER,
)

# Every agent shown to the user, in diagram order.
WORKFLOW_AGENTS: tuple[PipelineAgent, ...] = (
    PipelineAgent.ORCHESTRATOR,
    *PIPELINE_STEPS,
)

# Outputs each step reads. A step can start once the planned steps it
# depends on are done; when a step redoes its work, every step that
# (directly or not) depends on it is out of date and runs again.
STEP_DEPENDENCIES: dict[PipelineAgent, frozenset[PipelineAgent]] = {
    PipelineAgent.CV: frozenset(),
    PipelineAgent.JOB_SEARCH: frozenset({PipelineAgent.CV}),
    PipelineAgent.MATCHING: frozenset({PipelineAgent.CV, PipelineAgent.JOB_SEARCH}),
    PipelineAgent.CAREER_ADVISOR: frozenset(
        {PipelineAgent.CV, PipelineAgent.JOB_SEARCH, PipelineAgent.MATCHING}
    ),
    PipelineAgent.COVER_LETTER_WRITER: frozenset({PipelineAgent.CV}),
    PipelineAgent.REVIEWER: frozenset(
        step for step in PIPELINE_STEPS if step != PipelineAgent.REVIEWER
    ),
}


def downstream_of(agent: PipelineAgent) -> set[PipelineAgent]:
    """Steps whose inputs change when ``agent`` redoes its work."""
    found: set[PipelineAgent] = set()
    frontier = {agent}
    while frontier:
        current = frontier.pop()
        for step, needs in STEP_DEPENDENCIES.items():
            if current in needs and step not in found:
                found.add(step)
                frontier.add(step)
    return found


class ReviewTarget(StrEnum):
    """Agents the Reviewer can send work back to."""

    CV = PipelineAgent.CV.value
    JOB_SEARCH = PipelineAgent.JOB_SEARCH.value
    MATCHING = PipelineAgent.MATCHING.value
    COVER_LETTER_WRITER = PipelineAgent.COVER_LETTER_WRITER.value


# --------------------------------------------------------------------------
# Orchestrator: what the user asks for
# --------------------------------------------------------------------------
class UserGoal(StrEnum):
    RECOMMEND_JOBS = "recommend_jobs"
    SEARCH_JOBS = "search_jobs"
    MATCH_JOB = "match_job"
    REVIEW_CV = "review_cv"
    CAREER_PLAN = "career_plan"
    COVER_LETTER = "cover_letter"
    # The user disputes an earlier answer of this conversation.
    CRITIQUE = "critique"
    GENERAL = "general"


USER_GOAL_LABELS: dict[UserGoal, str] = {
    UserGoal.RECOMMEND_JOBS: "đề xuất việc làm phù hợp với CV",
    UserGoal.SEARCH_JOBS: "tìm việc làm",
    UserGoal.MATCH_JOB: "so khớp CV với công việc",
    UserGoal.REVIEW_CV: "nhận xét và cải thiện CV",
    UserGoal.CAREER_PLAN: "lộ trình kỹ năng và nghề nghiệp",
    UserGoal.COVER_LETTER: "viết thư ứng tuyển",
    UserGoal.CRITIQUE: "phản biện kết quả trước",
    UserGoal.GENERAL: "hỏi đáp",
}


class MissingInput(StrEnum):
    CV = "cv"
    JOB_DESCRIPTION = "job_description"
    SEARCH_TOPIC = "search_topic"
    # A critique when the conversation has no earlier answer to dispute.
    PREVIOUS_RESULT = "previous_result"
    # A new letter for a job whose letter the user already approved, without
    # saying that a new version is wanted.
    LETTER_REWRITE = "letter_rewrite"


class CritiqueAspect(StrEnum):
    """Which earlier result the user disputes."""

    # A fit score or a missing requirement ("tôi có Docker mà").
    JOB_FIT = "job_fit"
    # The kind of jobs shown ("tôi chỉ muốn làm remote", "không phải Java").
    JOB_PREFERENCE = "job_preference"
    CV_REVIEW = "cv_review"
    CAREER_PLAN = "career_plan"
    COVER_LETTER = "cover_letter"


# The agent that answers each kind of critique.
CRITIQUE_OWNERS: dict[CritiqueAspect, PipelineAgent] = {
    CritiqueAspect.JOB_FIT: PipelineAgent.MATCHING,
    CritiqueAspect.JOB_PREFERENCE: PipelineAgent.JOB_SEARCH,
    CritiqueAspect.CV_REVIEW: PipelineAgent.CV,
    CritiqueAspect.CAREER_PLAN: PipelineAgent.CAREER_ADVISOR,
    CritiqueAspect.COVER_LETTER: PipelineAgent.COVER_LETTER_WRITER,
}


class CritiqueVerdict(StrEnum):
    ACCEPTED = "accepted"
    PARTIAL = "partial"
    REJECTED = "rejected"


class CritiqueResponse(RecommendationSchema):
    """How an agent answered the user's objection."""

    agent: PipelineAgent
    aspect: CritiqueAspect
    verdict: CritiqueVerdict
    reply: str = Field(min_length=1, max_length=1_000)
    evidence: list[str] = Field(default_factory=list, max_length=6)


class RequestAnalysisDraft(RecommendationSchema):
    """What the Orchestrator's LLM extracts from the user's message."""

    goals: list[UserGoal] = Field(
        min_length=1,
        max_length=3,
        description="What the user wants, most important first.",
    )
    summary: str = Field(
        min_length=1,
        max_length=300,
        description="One Vietnamese sentence restating the request.",
    )
    search_query: str | None = Field(
        default=None,
        max_length=200,
        description=(
            "Short job search query (role and key skills) when the user names "
            "the kind of job to look for; null otherwise."
        ),
    )
    location: str | None = Field(
        default=None, max_length=100, description="City the user asks for, if any."
    )
    target_role: str | None = Field(
        default=None,
        max_length=150,
        description="Role the user wants to reach or apply for, if named.",
    )
    job_refs: list[str] = Field(
        default_factory=list,
        max_length=5,
        description=(
            "Refs (J1, J2...) of previously shown jobs the request is about, "
            "e.g. 'việc thứ hai' -> J2."
        ),
    )
    jd_in_message: bool = Field(
        default=False,
        description="True when the message itself contains a job description.",
    )
    critique_aspect: CritiqueAspect | None = Field(
        default=None,
        description=(
            "critique goal only: which earlier result the user disputes "
            "(job_fit, job_preference, cv_review, career_plan, cover_letter)."
        ),
    )
    critique: str | None = Field(
        default=None,
        max_length=400,
        description=(
            "critique goal only: the user's objection in one Vietnamese "
            "sentence, keeping every concrete claim (skill, project, "
            "preference, what to change)."
        ),
    )
    claimed_skills: list[str] = Field(
        default_factory=list,
        max_length=5,
        description=(
            "critique goal only: skills or tools the user says they have but "
            "the earlier result counted as missing."
        ),
    )
    rewrite_approved_letter: bool = Field(
        default=False,
        description=(
            "True only when the user explicitly asks for a new or changed "
            "version of a letter listed in APPROVED_LETTERS ('viết lại', "
            "'bản mới', 'sửa thư')."
        ),
    )


class RequestAnalysis(RequestAnalysisDraft):
    source: Literal["llm", "rules"] = "rules"
    missing_inputs: list[MissingInput] = Field(default_factory=list)


class PipelineMessage(RecommendationSchema):
    seq: int = Field(ge=1)
    sender: PipelineAgent
    receiver: PipelineAgent
    kind: MessageKind
    content: str = Field(min_length=1, max_length=2_000)
    status: ReportStatus | None = None
    # Sequence number of the message this one answers.
    reply_to: int | None = Field(default=None, ge=1)
    data: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)


# --------------------------------------------------------------------------
# CV Agent
# --------------------------------------------------------------------------
class CVSectionGap(StrEnum):
    SKILLS = "skills"
    EXPERIENCE_OR_PROJECTS = "experience_or_projects"
    EDUCATION = "education"


CV_SECTION_GAP_LABELS: dict[CVSectionGap, str] = {
    CVSectionGap.SKILLS: "kỹ năng",
    CVSectionGap.EXPERIENCE_OR_PROJECTS: "kinh nghiệm làm việc hoặc dự án",
    CVSectionGap.EDUCATION: "học vấn",
}


class CVCompleteness(RecommendationSchema):
    skills: int = Field(ge=0)
    work_experiences: int = Field(ge=0)
    projects: int = Field(ge=0)
    educations: int = Field(ge=0)
    certifications: int = Field(ge=0)
    languages: int = Field(ge=0)
    has_summary: bool
    needs_review: bool
    missing_sections: list[CVSectionGap] = Field(default_factory=list)

    @property
    def is_sufficient(self) -> bool:
        return not self.missing_sections


# --------------------------------------------------------------------------
# Candidate Profiler Agent
# --------------------------------------------------------------------------
class CandidateProfileDraft(RecommendationSchema):
    """What the Candidate Profiler LLM writes."""

    headline: str = Field(
        min_length=1,
        max_length=300,
        description=(
            "One Vietnamese line: the candidate's current role, level and "
            "main stack, e.g. 'Backend developer Python, khoảng 2 năm kinh nghiệm'."
        ),
    )
    target_roles: list[str] = Field(
        min_length=1,
        max_length=3,
        description="Job titles the CV supports best, most suitable first.",
    )
    seniority: SeniorityLevel = Field(
        description="Level the CV supports; unknown if it cannot be judged."
    )
    core_skills: list[str] = Field(
        default_factory=list,
        max_length=12,
        description=(
            "Skills the CV shows with evidence (work, projects), strongest first."
        ),
    )
    domains: list[str] = Field(
        default_factory=list,
        max_length=5,
        description="Industries or problem domains the candidate worked in.",
    )
    search_queries: list[str] = Field(
        min_length=1,
        max_length=3,
        description=(
            "Short job search queries (role + 1-3 core skills), most relevant "
            "first. Each query must differ from the others."
        ),
    )
    strengths: list[str] = Field(default_factory=list, max_length=5)
    missing_information: list[str] = Field(
        default_factory=list,
        max_length=5,
        description="Information an employer would expect but the CV does not show.",
    )


class CandidateProfile(CandidateProfileDraft):
    years_of_experience: float | None = Field(default=None, ge=0)
    location: str | None = None
    source: Literal["llm", "rules"] = "rules"


class CVEvidenceAnswer(RecommendationSchema):
    """The CV Agent's answer to another agent's question about the CV."""

    found: bool
    answer: str = Field(min_length=1, max_length=800)
    # Verbatim CV excerpts ("projects[0].technologies: Docker Compose").
    evidence: list[str] = Field(default_factory=list, max_length=6)
    # The original file was read again to answer.
    reread: bool = False
    # A skill found in the CV text was added to the profile's skill list.
    added_skill: str | None = None
    source: DecisionSource = DecisionSource.POLICY


# --------------------------------------------------------------------------
# Job Search Agent
# --------------------------------------------------------------------------
class SearchRound(RecommendationSchema):
    round: int = Field(ge=1)
    query: str
    total: int = Field(ge=0)
    returned: int = Field(ge=0)
    new_jobs: int = Field(ge=0)
    attempts: int = Field(default=1, ge=1)
    feedback: str | None = None


class SkillDemand(RecommendationSchema):
    """How many indexed job posts ask for a skill (Job Search's answer to
    the Career Advisor)."""

    skill: str
    jobs: int = Field(ge=0)
    query: str


class LevelShare(RecommendationSchema):
    """Open jobs of a role at one seniority level, and what they ask for."""

    level: str
    jobs: int = Field(ge=0)
    # Of the role's jobs whose level is known.
    share: float = Field(ge=0.0, le=1.0)
    top_skills: list[str] = Field(default_factory=list, max_length=8)


class SalaryBand(RecommendationSchema):
    """Stated salaries of a role at one level, in one currency and pay
    period (never converted). ``level`` is "all" for every level together."""

    level: str
    currency: str
    period: str
    jobs: int = Field(ge=0)
    p25: float = Field(ge=0.0)
    median: float = Field(ge=0.0)
    p75: float = Field(ge=0.0)


class MonthDemand(RecommendationSchema):
    """Jobs of a role posted in a month, out of every job posted that month."""

    month: str = Field(pattern=r"^\d{4}-\d{2}$")
    jobs: int = Field(ge=0)
    total: int = Field(ge=0)
    share: float = Field(ge=0.0, le=1.0)


TrendDirection = Literal["up", "down", "flat", "unknown"]


class MarketOutlook(RecommendationSchema):
    """What the job store says about one role: the Career Advisor's market
    tools fill the parts the agent decided to check."""

    role: str = Field(min_length=1, max_length=150)
    # Title keywords the job posts were matched on.
    terms: list[str] = Field(default_factory=list)
    jobs: int = Field(default=0, ge=0)
    unknown_level: int = Field(default=0, ge=0)
    levels: list[LevelShare] = Field(default_factory=list)
    salaries: list[SalaryBand] = Field(default_factory=list)
    trend: list[MonthDemand] = Field(default_factory=list)
    trend_direction: TrendDirection | None = None
    # First and last month of the data the numbers come from (YYYY-MM).
    window: list[str] = Field(default_factory=list, max_length=2)
    checked: list[Literal["levels", "salary", "trend"]] = Field(default_factory=list)
    caveats: list[str] = Field(default_factory=list, max_length=8)


JobOrigin = Literal["search", "user", "previous"]


class JobPosting(RecommendationSchema):
    """A job the agents work on: found by the search, pasted by the user or
    picked from an earlier answer."""

    job_id: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    title: str = Field(min_length=1, max_length=500)
    company: str | None = Field(default=None, max_length=500)
    location: str | None = Field(default=None, max_length=500)
    source_url: str | None = None
    seniority_level: SeniorityLevel = SeniorityLevel.UNKNOWN
    work_mode: WorkMode = WorkMode.UNKNOWN
    skills: list[str] = Field(default_factory=list)
    description: str = Field(min_length=1)
    origin: JobOrigin = "search"

    @classmethod
    def from_normalized(
        cls, job: NormalizedJob, *, origin: JobOrigin = "search"
    ) -> "JobPosting":
        return cls(
            job_id=job.job_id,
            title=job.title,
            company=job.company,
            location=job.location,
            source_url=str(job.source_url),
            seniority_level=job.seniority_level,
            work_mode=job.work_mode,
            skills=list(job.skills),
            description=job.description,
            origin=origin,
        )

    @classmethod
    def from_text(cls, text: str, *, title: str | None = None) -> "JobPosting":
        """A job description pasted by the user."""
        body = text.strip()
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        return cls(
            job_id=digest,
            title=(title or "Công việc trong JD bạn gửi").strip()[:500],
            description=body,
            origin="user",
        )

    def to_match_target(self) -> JobMatchTarget:
        return JobMatchTarget(
            job_id=self.job_id,
            title=self.title,
            company=self.company,
            description=self.description,
            skills=self.skills[:100],
            seniority_level=self.seniority_level,
            location=self.location,
            work_mode=self.work_mode,
        )


def _as_posting(value: Any) -> Any:
    return (
        JobPosting.from_normalized(value) if isinstance(value, NormalizedJob) else value
    )


class FoundJob(RecommendationSchema):
    job: JobPosting
    search_round: int = Field(ge=0)
    search_rank: int = Field(ge=1)
    search_score: float | None = None

    _coerce_job = field_validator("job", mode="before")(_as_posting)


# --------------------------------------------------------------------------
# JD Parser (tool of the Job Search and Matching agents)
# --------------------------------------------------------------------------
class ParsedRequirement(RecommendationSchema):
    requirement_id: str
    dimension: MatchDimension
    text: str
    mandatory: bool = False
    min_years: float | None = None


class JDQuality(RecommendationSchema):
    description_chars: int = Field(ge=0)
    requirement_count: int = Field(ge=0)
    skill_count: int = Field(ge=0)
    dimensions: list[MatchDimension] = Field(default_factory=list)
    is_sufficient: bool
    issues: list[str] = Field(default_factory=list)


class ParsedJob(RecommendationSchema):
    job: JobPosting
    # 0 for jobs the user named (pasted JD, job from an earlier answer).
    search_round: int = Field(ge=0)
    search_rank: int = Field(ge=1)
    search_score: float | None = None
    requirements: list[ParsedRequirement] = Field(default_factory=list)
    quality: JDQuality

    _coerce_job = field_validator("job", mode="before")(_as_posting)


# --------------------------------------------------------------------------
# Matching Agent
# --------------------------------------------------------------------------
class MatchOutcomeStatus(StrEnum):
    SUCCESS = "success"
    FAILED = "failed"
    SKIPPED = "skipped"


class JobMatchOutcome(RecommendationSchema):
    job_id: str
    status: MatchOutcomeStatus
    match: JobMatchingResult | None = None
    error_code: str | None = Field(default=None, max_length=100)
    # 2+ when the job was scored again (Reviewer feedback, new CV evidence).
    attempt: int = Field(default=1, ge=1)
    reviewer_feedback: str | None = None
    # Score before the latest re-scoring, and the CV evidence that caused it.
    previous_score: float | None = Field(default=None, ge=0.0, le=100.0)
    verified_evidence: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------
# Reviewer Agent
# --------------------------------------------------------------------------
class ReviewIssue(RecommendationSchema):
    target: ReviewTarget
    code: str = Field(min_length=1, max_length=60)
    message: str = Field(min_length=1, max_length=600)
    job_ids: list[str] = Field(default_factory=list)


class ReviewDecision(RecommendationSchema):
    round: int = Field(ge=1)
    approved: bool
    target: ReviewTarget | None = None
    reason: str = Field(min_length=1, max_length=1_000)
    issues: list[ReviewIssue] = Field(default_factory=list)
    job_ids: list[str] = Field(default_factory=list)
    search_query: str | None = None
    # The results are weak and only the user can improve them: shown as they
    # are, with this question to the user.
    user_question: str | None = Field(default=None, max_length=600)
    # What the Reviewer looked at before deciding (its tool calls and what
    # they showed) and who chose each step.
    checks: list[str] = Field(default_factory=list)
    trace: list[dict[str, str]] = Field(default_factory=list)
    source: DecisionSource


# --------------------------------------------------------------------------
# Answer composer (tool of the Orchestrator)
# --------------------------------------------------------------------------
class JobVerdict(StrEnum):
    APPLY_NOW = "apply_now"
    APPLY_AFTER_UPSKILLING = "apply_after_upskilling"
    STRETCH = "stretch"
    NOT_RECOMMENDED = "not_recommended"


class JobAdviceDraft(RecommendationSchema):
    job_ref: str = Field(
        min_length=1, max_length=10, description="Reference of the job, e.g. J1."
    )
    verdict: JobVerdict
    reason: str = Field(
        min_length=1,
        max_length=600,
        description="Vietnamese: why this verdict, citing the match evidence.",
    )
    next_action: str = Field(
        min_length=1,
        max_length=400,
        description="Vietnamese: the one concrete thing to do for this job.",
    )


class SkillGapAdvice(RecommendationSchema):
    skill: str = Field(min_length=1, max_length=200)
    priority: AdvicePriority
    reason: str = Field(min_length=1, max_length=600)
    action: str = Field(min_length=1, max_length=600)


class FinalRecommendationDraft(RecommendationSchema):
    """What the Final Recommendation LLM writes (all text in Vietnamese)."""

    headline: str = Field(
        min_length=1, max_length=300, description="One-sentence conclusion."
    )
    answer: str = Field(
        min_length=1,
        max_length=4_000,
        description=(
            "The reply to the user's message. Short paragraphs; lines starting "
            "with '- ' become bullets and **text** is bold."
        ),
    )
    job_advice: list[JobAdviceDraft] = Field(default_factory=list, max_length=10)
    skill_gaps: list[SkillGapAdvice] = Field(default_factory=list, max_length=6)
    cv_improvements: list[str] = Field(default_factory=list, max_length=6)
    next_steps: list[str] = Field(default_factory=list, max_length=6)


class RecommendedJob(RecommendationSchema):
    """A job the CV was matched against, with its fit score."""

    rank: int = Field(ge=1)
    job_id: str
    title: str
    company: str | None = None
    location: str | None = None
    source_url: str | None = None
    origin: JobOrigin = "search"
    seniority_level: SeniorityLevel = SeniorityLevel.UNKNOWN
    work_mode: WorkMode = WorkMode.UNKNOWN
    skills: list[str] = Field(default_factory=list)
    overall_score: float = Field(ge=0.0, le=100.0)
    recommendation: MatchRecommendation
    confidence: float = Field(ge=0.0, le=1.0)
    breakdown: JobMatchingBreakDown
    verdict: JobVerdict
    reason: str
    next_action: str
    strengths: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    matched_requirements: int = Field(default=0, ge=0)
    partial_requirements: int = Field(default=0, ge=0)
    missing_requirements: int = Field(default=0, ge=0)
    missing_mandatory: list[str] = Field(default_factory=list)
    match_attempts: int = Field(default=1, ge=1)
    previous_score: float | None = None
    verified_evidence: list[str] = Field(default_factory=list)


class JobListing(RecommendationSchema):
    """A job found by the search but not matched (no CV to match against)."""

    rank: int = Field(ge=1)
    job_id: str
    title: str
    company: str | None = None
    location: str | None = None
    source_url: str | None = None
    seniority_level: SeniorityLevel = SeniorityLevel.UNKNOWN
    work_mode: WorkMode = WorkMode.UNKNOWN
    skills: list[str] = Field(default_factory=list)
    search_score: float | None = None
    requirement_count: int = Field(default=0, ge=0)
    is_sufficient: bool = True


class ReviewRevision(RecommendationSchema):
    round: int = Field(ge=1)
    target: ReviewTarget
    reason: str


class ReviewSummary(RecommendationSchema):
    rounds: int = Field(ge=0)
    revisions: list[ReviewRevision] = Field(default_factory=list)
    approved_reason: str | None = None
    # Problems still present when the Reviewer approved (no retries left).
    remaining_issues: list[str] = Field(default_factory=list)


class RecommendationStats(RecommendationSchema):
    search_rounds: int = Field(ge=0)
    jobs_found: int = Field(ge=0)
    jds_parsed: int = Field(ge=0)
    usable_jds: int = Field(ge=0)
    jobs_matched: int = Field(ge=0)
    match_failures: int = Field(ge=0)


class FinalRecommendation(RecommendationSchema):
    """The complete answer to one user message."""

    request: str = ""
    goals: list[UserGoal] = Field(default_factory=list)
    headline: str
    answer: str
    missing_inputs: list[MissingInput] = Field(default_factory=list)
    candidate: CandidateProfile | None = None
    cv_completeness: CVCompleteness | None = None
    recommended_jobs: list[RecommendedJob] = Field(default_factory=list)
    job_listings: list[JobListing] = Field(default_factory=list)
    skill_gaps: list[SkillGapAdvice] = Field(default_factory=list)
    cv_improvements: list[str] = Field(default_factory=list)
    next_steps: list[str] = Field(default_factory=list)
    cv_review: CVAnalysisResult | None = None
    career_plan: CareerAdviceResult | None = None
    cover_letter: CoverLetterResult | None = None
    # The job the cover letter was written for, so the user can ask to revise it.
    cover_letter_job: JobPosting | None = None
    # Job Search's answer to the Career Advisor: demand per skill.
    market_demand: list[SkillDemand] = Field(default_factory=list)
    # The Career Advisor's market tools: levels, salary and trend per role.
    market_outlook: list[MarketOutlook] = Field(default_factory=list)
    # How the agents answered the user's objection to the previous answer.
    critique_responses: list[CritiqueResponse] = Field(default_factory=list)
    # The results are weak or the work stopped at a limit, or a new letter
    # replaces one the user approved: why, and the one question that lets
    # the user steer the next message.
    limitations: list[str] = Field(default_factory=list)
    follow_up_question: str | None = None
    # The jobs shown (J1, J2... in order), kept so a later message can refer
    # to them ("viết thư cho việc thứ hai").
    job_postings: list[JobPosting] = Field(default_factory=list)
    review: ReviewSummary = Field(default_factory=lambda: ReviewSummary(rounds=0))
    stats: RecommendationStats = Field(
        default_factory=lambda: RecommendationStats(
            search_rounds=0,
            jobs_found=0,
            jds_parsed=0,
            usable_jds=0,
            jobs_matched=0,
            match_failures=0,
        )
    )
    generated_by: Literal["llm", "rules"]
    created_at: datetime = Field(default_factory=utc_now)


class ApprovedLetter(RecommendationSchema):
    """A cover letter the user approved earlier in the conversation."""

    run_id: UUID
    job: JobPosting
    subject: str
    approved_at: datetime


# --------------------------------------------------------------------------
# Runs and conversations (API)
# --------------------------------------------------------------------------
class RecommendationRunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class AgentStepStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    SKIPPED = "skipped"


class AgentStep(RecommendationSchema):
    agent: PipelineAgent
    status: AgentStepStatus = AgentStepStatus.PENDING
    runs: int = Field(default=0, ge=0)
    last_report: str | None = None
    last_status: ReportStatus | None = None


class ConversationTurn(RecommendationSchema):
    """One earlier exchange, as the Orchestrator sees it."""

    user: str
    assistant: str


class AssistantMessageRequest(RecommendationSchema):
    message: str = Field(default="", max_length=6_000)
    cv_id: str | None = Field(default=None, min_length=1, max_length=100)
    thread_id: UUID | None = None


class RecommendationRunData(RecommendationSchema):
    """One turn of a conversation: the user's message and the answer."""

    run_id: UUID
    # Runs saved before conversations existed have no thread: their own id.
    thread_id: UUID | None = None
    message: str = ""
    cv_id: str | None = None
    status: RecommendationRunStatus
    goals: list[UserGoal] = Field(default_factory=list)
    plan: list[PipelineAgent] = Field(default_factory=list)
    current_agent: PipelineAgent | None = None
    steps: list[AgentStep] = Field(default_factory=list)
    messages: list[PipelineMessage] = Field(default_factory=list)
    result: FinalRecommendation | None = None
    # When the user approved the cover letter in this answer (None: not yet).
    cover_letter_approved_at: datetime | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    completed_at: datetime | None = None

    @property
    def conversation_id(self) -> UUID:
        return self.thread_id or self.run_id


class ConversationSummary(RecommendationSchema):
    thread_id: UUID
    title: str
    cv_id: str | None = None
    turns: int = Field(ge=0)
    last_status: RecommendationRunStatus
    created_at: datetime
    updated_at: datetime


class ConversationData(ConversationSummary):
    runs: list[RecommendationRunData] = Field(default_factory=list)

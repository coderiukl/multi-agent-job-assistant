from typing import TypedDict

from app.schemas.career_advice import CareerAdviceResult
from app.schemas.cover_letter import CoverLetterResult
from app.schemas.cv_analysis import CVAnalysisResult
from app.schemas.cv_profile import CVProfile
from app.schemas.recommendation import (
    CandidateProfile,
    ConversationTurn,
    CVCompleteness,
    FinalRecommendation,
    FoundJob,
    JobMatchOutcome,
    JobPosting,
    ParsedJob,
    PipelineAgent,
    PipelineMessage,
    RequestAnalysis,
    ReviewDecision,
    SearchRound,
)


class RecommendationState(TypedDict, total=False):
    # Input: the user's message, the attached CV (optional) and what the
    # conversation already holds.
    run_id: str
    request: str
    cv_id: str | None
    history: list[ConversationTurn]
    previous_jobs: list[JobPosting]

    # Orchestrator. analysis is what the user wants; plan the agents that
    # will work on it; target_jobs the jobs the user named (pasted JD, job
    # from an earlier answer).
    analysis: RequestAnalysis | None
    plan: list[PipelineAgent]
    target_jobs: list[JobPosting]

    # Coordination. messages is the shared log every agent posts to;
    # next_agent is who acts next (set by the Orchestrator or the Reviewer);
    # completed_steps are the planned steps whose output is up to date.
    messages: list[PipelineMessage]
    next_agent: PipelineAgent | None
    completed_steps: list[PipelineAgent]
    steps_taken: int
    # Times the Reviewer sent work back, per target agent.
    revision_counts: dict[str, int]

    # CV Parser Agent
    cv_profile: CVProfile | None
    cv_completeness: CVCompleteness | None

    # Candidate Profiler Agent
    candidate_profile: CandidateProfile | None

    # Job Search Agent
    search_rounds: list[SearchRound]
    found_jobs: list[FoundJob]

    # JD Parser Agent
    parsed_jobs: list[ParsedJob]

    # Matching Agent (one outcome per job)
    match_outcomes: list[JobMatchOutcome]

    # Specialists
    cv_review: CVAnalysisResult | None
    career_plan: CareerAdviceResult | None
    cover_letter: CoverLetterResult | None
    # Agents whose last attempt failed (their error code).
    agent_errors: dict[str, str]

    # Reviewer Agent
    reviews: list[ReviewDecision]

    # Output
    final_recommendation: FinalRecommendation | None

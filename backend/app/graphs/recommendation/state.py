from typing import TypedDict

from app.schemas.career_advice import CareerAdviceResult
from app.schemas.cover_letter import CoverLetterResult
from app.schemas.cv_analysis import CVAnalysisResult
from app.schemas.cv_profile import CVProfile
from app.schemas.recommendation import (
    CandidateProfile,
    ApprovedLetter,
    ConversationTurn,
    CritiqueResponse,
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
    MarketOutlook,
    SkillDemand,
)


class RecommendationState(TypedDict, total=False):
    # Input: the user's message, the attached CV (optional) and what the
    # conversation already holds (the previous answer, the jobs it showed).
    run_id: str
    request: str
    cv_id: str | None
    history: list[ConversationTurn]
    previous_jobs: list[JobPosting]
    previous_result: FinalRecommendation | None
    # Cover letters the user approved earlier in the conversation.
    approved_letters: list[ApprovedLetter]

    # Orchestrator. analysis is what the user wants; plan the agents that
    # will work on it; target_jobs the jobs the user named (pasted JD, job
    # from an earlier answer).
    analysis: RequestAnalysis | None
    plan: list[PipelineAgent]
    target_jobs: list[JobPosting]

    # Coordination. messages is the shared log every agent posts to (the
    # blackboard and the trace); next_agent is who acts next (None: the
    # Orchestrator composes the answer); completed_steps are the planned
    # steps whose output is up to date.
    messages: list[PipelineMessage]
    next_agent: PipelineAgent | None
    completed_steps: list[PipelineAgent]
    steps_taken: int
    # Times the Reviewer sent work back, per target agent.
    revision_counts: dict[str, int]
    # Agent-to-agent requests (feedback messages between workers) the
    # Orchestrator has handled, and how many it honoured per sender>receiver.
    handled_requests: list[int]
    request_counts: dict[str, int]
    # Retries after a failure, per agent.
    retry_counts: dict[str, int]
    # Why the Orchestrator decided to finish, and how: "completed" (every
    # planned step done), "early" (a step reported nothing usable) or
    # "step_budget" (orchestrator_max_steps used up).
    finish_reason: str | None
    stop_reason: str | None

    # CV Agent
    cv_profile: CVProfile | None
    cv_completeness: CVCompleteness | None
    candidate_profile: CandidateProfile | None
    cv_review: CVAnalysisResult | None

    # Job Search Agent (the JD Parser tool turns found jobs into parsed jobs)
    search_rounds: list[SearchRound]
    found_jobs: list[FoundJob]
    parsed_jobs: list[ParsedJob]

    # Matching Agent (one outcome per job)
    match_outcomes: list[JobMatchOutcome]

    # Career Advisor Agent (and the Job Search Agent's answer about demand)
    career_plan: CareerAdviceResult | None
    market_demand: list[SkillDemand]
    # The Career Advisor's market tools: levels, salary and trend per role.
    market_outlook: list[MarketOutlook]

    # Cover Letter Writer Agent
    cover_letter: CoverLetterResult | None
    cover_letter_job: JobPosting | None

    # Agents whose last attempt failed (their error code).
    agent_errors: dict[str, str]
    # How the agents answered the user's critique of the previous answer.
    critique_responses: list[CritiqueResponse]

    # Reviewer Agent
    reviews: list[ReviewDecision]

    # Output
    final_recommendation: FinalRecommendation | None

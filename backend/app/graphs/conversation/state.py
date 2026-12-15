from typing import Annotated, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages

from app.schemas.agent_protocol import AgentMessage, Handoff
from app.schemas.career_advice import CareerAdviceResult
from app.schemas.conversation import (
    ConversationRoute,
    ConversationStatus,
    RequiredInput,
)
from app.schemas.conversation_search_context import ConversationSearchContext
from app.schemas.conversations_intent import IntentAnalysisResult
from app.schemas.cover_letter import CoverLetterResult
from app.schemas.cv_analysis import CVAnalysisResult
from app.schemas.cv_profile import CVProfile
from app.schemas.human_review import HumanReviewDecision, HumanReviewRequest
from app.schemas.job import NormalizedJob
from app.schemas.job_matching import JobMatchingResult, JobMatchTarget
from app.schemas.job_search import JobSearchResult
from app.schemas.job_search_agent import JobSearchAgentTrace
from app.schemas.workflow import (
    MatchingExecutionSummary,
    WorkflowJobMatch,
    WorkflowJobMatchOutcome,
    WorkflowPlan,
)


class ConversationState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]

    # Dữ liệu từ request
    message: str
    turn_id: str
    contextual_message: str
    conversation_history: str

    cv_id: str | None
    cv_name: str | None
    job_description: str | None
    # True when this turn's request carried job_description explicitly, so a
    # freshly pasted JD wins over jobs remembered from earlier turns.
    job_description_provided: bool

    # Context được backend xác thực
    cv_profile: CVProfile | None
    has_cv: bool
    has_jd: bool
    search_context: ConversationSearchContext

    # Conversation focus kept ACROSS turns (never reset in prepare_turn), so
    # "the job just found" / "this job" can be resolved later (BUG-005/006).
    recent_jobs: list[NormalizedJob]
    last_matching_results: list[JobMatchingResult]
    last_matching_cv_id: str | None

    # Kết quả Intent Analysis
    intent: IntentAnalysisResult

    # Workflow
    workflow: WorkflowPlan | None

    # Multi-agent communication (reset every turn). agent_messages is the
    # shared message log every agent posts to; handoff is the Supervisor's
    # current assignment, read by the router.
    agent_messages: list[AgentMessage]
    handoff: Handoff | None

    # Kết quả điều phối
    route: ConversationRoute
    status: ConversationStatus
    missing_inputs: list[RequiredInput]

    # Kết quả của các business agent
    cv_analysis_result: CVAnalysisResult | None
    career_advice_result: CareerAdviceResult | None
    job_search_result: JobSearchResult | None
    # How the job search agent reached job_search_result (attempts, choice).
    job_search_trace: JobSearchAgentTrace | None
    job_matching_result: JobMatchingResult | None
    workflow_job_matches: list[WorkflowJobMatch]
    workflow_job_match_outcomes: list[WorkflowJobMatchOutcome]
    matching_execution: MatchingExecutionSummary | None
    cover_letter_result: CoverLetterResult | None

    # Nội dung trả về người dùng
    assistant_message: str

    # Human-in-the-loop
    human_review_request: HumanReviewRequest | None
    human_review_decision: HumanReviewDecision | None
    cover_letter_job: JobMatchTarget | None
    cover_letter_instructions: str | None
    cover_letter_draft_review: HumanReviewRequest | None
    cover_letter_draft_decision: HumanReviewDecision | None

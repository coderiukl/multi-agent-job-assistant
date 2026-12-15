from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.schemas.agent_protocol import AgentMessage
from app.schemas.career_advice import CareerAdviceResult
from app.schemas.conversation_search_context import ConversationSearchContext
from app.schemas.conversations_intent import IntentAnalysisResult
from app.schemas.cover_letter import CoverLetterResult
from app.schemas.cv_analysis import CVAnalysisResult
from app.schemas.human_review import HumanReviewRequest
from app.schemas.job_matching import JobMatchingResult
from app.schemas.job_search import JobSearchResult
from app.schemas.job_search_agent import JobSearchAgentTrace
from app.schemas.workflow import (
    MatchingExecutionSummary,
    WorkflowJobMatch,
    WorkflowJobMatchOutcome,
    WorkflowPlan,
)


class ConversationRoute(StrEnum):
    CLARIFICATION = "clarification"
    SMALL_TALK = "small_talk"
    GENERAL_QUESTION = "general_question"
    OUT_OF_SCOPE = "out_of_scope"

    CV_ANALYSIS = "cv_analysis"
    JOB_SEARCH = "job_search"
    JOB_MATCHING = "job_matching"
    CAREER_ADVICE = "career_advice"
    COVER_LETTER = "cover_letter"


class ConversationStatus(StrEnum):
    COMPLETED = "completed"
    NEEDS_CLARIFICATION = "needs_clarification"
    ROUTED = "routed"
    WAITING_FOR_HUMAN = "waiting_for_human"
    PARTIAL_SUCCESS = "partial_success"
    FAILED = "failed"


class RequiredInput(StrEnum):
    CV = "cv"
    JOB_DESCRIPTION = "job_description"


class ConversationMessageData(BaseModel):
    message_id: str | None = None
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ConversationHistoryData(BaseModel):
    thread_id: UUID
    messages: list[ConversationMessageData] = Field(default_factory=list)
    cv_id: str | None = None
    cv_name: str | None = None
    job_description: str | None = None
    latest_result: dict[str, Any] | None = None
    pending_human_review: HumanReviewRequest | None = None
    search_context: ConversationSearchContext = Field(
        default_factory=ConversationSearchContext
    )


class ConversationThreadSummaryData(BaseModel):
    thread_id: UUID
    title: str = Field(min_length=1)
    preview: str = ""
    created_at: datetime
    updated_at: datetime
    has_cv: bool = False
    has_job_description: bool = False
    result_types: list[ConversationRoute] = Field(default_factory=list)
    has_pending_human_review: bool = False


class ConversationResponseData(BaseModel):
    thread_id: UUID
    turn_id: UUID | None = None
    assistant_message: str = Field(min_length=1)
    status: ConversationStatus
    route: ConversationRoute

    intent: IntentAnalysisResult

    cv_id: str | None = None
    missing_inputs: list[RequiredInput] = Field(default_factory=list)

    job_search_result: JobSearchResult | None = None
    job_search_trace: JobSearchAgentTrace | None = None
    job_matching_result: JobMatchingResult | None = None
    cv_analysis_result: CVAnalysisResult | None = None
    career_advice_result: CareerAdviceResult | None = None
    cover_letter_result: CoverLetterResult | None = None

    workflow: WorkflowPlan | None = None
    workflow_job_matches: list[WorkflowJobMatch] = Field(default_factory=list)
    workflow_job_match_outcomes: list[WorkflowJobMatchOutcome] = Field(
        default_factory=list
    )
    matching_execution: MatchingExecutionSummary | None = None
    # Communication log of the agents for this turn (Supervisor tasks,
    # worker results, feedback between workers, human approvals).
    agent_messages: list[AgentMessage] = Field(default_factory=list)

    human_review: HumanReviewRequest | None = None
    search_context: ConversationSearchContext = Field(
        default_factory=ConversationSearchContext
    )

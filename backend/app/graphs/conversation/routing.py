from enum import StrEnum

from app.graphs.conversation.state import ConversationState
from app.schemas.agent_protocol import AgentName, MessageKind, SupervisorTarget
from app.schemas.conversation import ConversationRoute
from app.schemas.conversations_intent import ConversationIntent
from app.schemas.human_review import HumanReviewAction
from app.schemas.workflow import WorkflowStep, WorkflowType

INTENT_TO_STATE: dict[ConversationIntent, ConversationRoute] = {
    ConversationIntent.CV_ANALYSIS: ConversationRoute.CV_ANALYSIS,
    ConversationIntent.JOB_SEARCH: ConversationRoute.JOB_SEARCH,
    ConversationIntent.JOB_MATCHING: ConversationRoute.JOB_MATCHING,
    ConversationIntent.CAREER_ADVICE: ConversationRoute.CAREER_ADVICE,
    ConversationIntent.COVER_LETTER: ConversationRoute.COVER_LETTER,
    ConversationIntent.GENERAL_QUESTION: ConversationRoute.GENERAL_QUESTION,
    ConversationIntent.SMALL_TALK: ConversationRoute.SMALL_TALK,
    ConversationIntent.OUT_OF_SCOPE: ConversationRoute.OUT_OF_SCOPE,
    ConversationIntent.CLARIFICATION: ConversationRoute.CLARIFICATION,
}

class IntentGateRoute(StrEnum):
    CLARIFICATION = "clarification"
    PLAN_WORKFLOW = "plan_workflow"

class WorkflowRoute(StrEnum):
    JOB_SEARCH = "job_search"
    JOB_MATCHING = "job_matching"
    CAREER_ADVICE = "career_advice"
    CV_ANALYSIS = "cv_analysis"
    COVER_LETTER = "cover_letter"
    END = "end"

class HumanReviewRoute(StrEnum):
    WORKFLOW_COVER_LETTER = "workflow_cover_letter"
    SINGLE_COVER_LETTER = "single_cover_letter"
    REJECTED = "rejected"
    # No job to write for: the review node already produced a clarification.
    NO_TARGET = "no_target"


class DraftReviewRoute(StrEnum):
    WORKFLOW_APPROVED = "workflow_approved"
    SINGLE_APPROVED = "single_approved"
    REJECTED = "rejected"

def route_after_analysis(state: ConversationState) -> IntentGateRoute:
    intent = state["intent"]

    if intent.primary_intent == ConversationIntent.CLARIFICATION:
        return IntentGateRoute.CLARIFICATION

    return IntentGateRoute.PLAN_WORKFLOW

def route_after_intent(state: ConversationState) -> ConversationRoute:
    intent = state["intent"]
    
    return INTENT_TO_STATE[intent.primary_intent]

SUPERVISOR_NODE = "supervisor"

# Worker node of each agent, per kind of workflow. A single-intent request
# uses the agent's standalone node (which writes its own reply); a
# multi-step workflow uses the workflow node (the reply is built at the end).
SINGLE_AGENT_NODES: dict[SupervisorTarget, str] = {
    SupervisorTarget.CV_ANALYSIS: "cv_analysis",
    SupervisorTarget.JOB_SEARCH: "workflow_job_search",
    SupervisorTarget.JOB_MATCHING: "job_matching",
    SupervisorTarget.CAREER_ADVICE: "career_advice",
    SupervisorTarget.COVER_LETTER: "human_review",
}
WORKFLOW_AGENT_NODES: dict[SupervisorTarget, str] = {
    SupervisorTarget.CV_ANALYSIS: "workflow_cv_analysis",
    SupervisorTarget.JOB_SEARCH: "workflow_job_search",
    SupervisorTarget.JOB_MATCHING: "workflow_job_matching",
    SupervisorTarget.CAREER_ADVICE: "workflow_career_advice",
    SupervisorTarget.COVER_LETTER: "human_review",
}


def route_workflow_start(state: ConversationState) -> str:
    """After planning: ask for missing input, answer non-business messages
    directly, or hand every business request to the Supervisor."""
    if state.get("missing_inputs"):
        return "clarification"

    workflow = state.get("workflow")
    if workflow is not None and workflow.steps:
        return SUPERVISOR_NODE

    return route_after_intent(state).value


def route_after_supervisor(state: ConversationState) -> str:
    handoff = state.get("handoff")
    workflow = state.get("workflow")
    single = workflow is None or workflow.workflow_type == WorkflowType.SINGLE_AGENT

    if handoff is None or handoff.target == SupervisorTarget.FINISH:
        if not single:
            return "workflow_response"
        # A standalone agent already wrote the reply; if none ran, the
        # workflow response explains that nothing was produced.
        ran = any(
            getattr(message, "kind", None) == MessageKind.RESULT
            and getattr(message, "receiver", None) == AgentName.SUPERVISOR
            for message in state.get("agent_messages") or []
        )
        return "record_assistant_message" if ran else "workflow_response"

    nodes = SINGLE_AGENT_NODES if single else WORKFLOW_AGENT_NODES
    return nodes[handoff.target]


def route_next_workflow_step(state: ConversationState) -> WorkflowRoute:
    workflow = state.get("workflow")

    if workflow is None:
        return WorkflowRoute.END

    # Never re-enter a step that already ran: a node that failed to advance
    # the plan would otherwise loop on its own self-edge (BUG-030).
    if workflow.current_step in workflow.completed_steps:
        return WorkflowRoute.END

    if workflow.current_step == WorkflowStep.JOB_SEARCH:
        return WorkflowRoute.JOB_SEARCH

    if workflow.current_step == WorkflowStep.JOB_MATCHING:
        return WorkflowRoute.JOB_MATCHING

    if workflow.current_step == WorkflowStep.CAREER_ADVICE:
        return WorkflowRoute.CAREER_ADVICE

    if workflow.current_step == WorkflowStep.CV_ANALYSIS:
        return WorkflowRoute.CV_ANALYSIS
    
    if workflow.current_step == WorkflowStep.COVER_LETTER:
        return WorkflowRoute.COVER_LETTER

    return WorkflowRoute.END

def route_after_human_review(state: ConversationState) -> HumanReviewRoute:
    decision = state.get("human_review_decision")

    if decision is None and state.get("human_review_request") is None:
        return HumanReviewRoute.NO_TARGET

    if decision is None:
        return HumanReviewRoute.REJECTED

    if decision.action != HumanReviewAction.APPROVE:
        return HumanReviewRoute.REJECTED

    workflow = state.get("workflow")

    if workflow is None or workflow.workflow_type == WorkflowType.SINGLE_AGENT:
        return HumanReviewRoute.SINGLE_COVER_LETTER

    return HumanReviewRoute.WORKFLOW_COVER_LETTER


def route_after_draft_review(state: ConversationState) -> DraftReviewRoute:
    decision = state.get("cover_letter_draft_decision")
    if decision is None or decision.action != HumanReviewAction.APPROVE:
        return DraftReviewRoute.REJECTED

    workflow = state.get("workflow")
    if workflow is None or workflow.workflow_type == WorkflowType.SINGLE_AGENT:
        return DraftReviewRoute.SINGLE_APPROVED
    return DraftReviewRoute.WORKFLOW_APPROVED

"""Communication protocol between the agents of the conversation graph.

Every agent talks through the shared graph state (the blackboard) by posting
``AgentMessage`` objects to ``ConversationState.agent_messages``:

* the Supervisor sends a ``task`` to the worker it hands the turn to;
* a worker answers with a ``result`` addressed to the Supervisor, and may
  address a ``feedback`` / ``inform`` message to another worker, which the
  Supervisor reads as a request to hand work to that worker;
* the user (human-in-the-loop) answers with ``approval`` / ``rejection``;
* the Supervisor closes the turn with ``final``.

The log of one turn is therefore the communication trace of the agents.
"""

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class AgentName(StrEnum):
    SUPERVISOR = "supervisor"
    CV_ANALYSIS = "cv_analysis_agent"
    JOB_SEARCH = "job_search_agent"
    JOB_MATCHING = "job_matching_agent"
    CAREER_ADVICE = "career_advice_agent"
    COVER_LETTER = "cover_letter_agent"
    USER = "user"


WORKER_AGENTS: tuple[AgentName, ...] = (
    AgentName.CV_ANALYSIS,
    AgentName.JOB_SEARCH,
    AgentName.JOB_MATCHING,
    AgentName.CAREER_ADVICE,
    AgentName.COVER_LETTER,
)


class MessageKind(StrEnum):
    # Supervisor -> worker: do this.
    TASK = "task"
    # Worker -> Supervisor: what I did and how it went.
    RESULT = "result"
    # Worker -> worker: your output is not good enough, redo it like this.
    FEEDBACK = "feedback"
    # Worker -> worker: information you should use in your own task.
    INFORM = "inform"
    # User -> agent (human-in-the-loop).
    APPROVAL = "approval"
    REJECTION = "rejection"
    # Supervisor -> user: the turn is finished.
    FINAL = "final"


class ReportStatus(StrEnum):
    OK = "ok"
    # The agent ran but found nothing to work on (e.g. no job found).
    NO_RESULTS = "no_results"
    # The agent ran but judged its own output weak (e.g. low job fit).
    LOW_QUALITY = "low_quality"
    NEEDS_INPUT = "needs_input"
    FAILED = "failed"


class AgentMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seq: int = Field(ge=1)
    sender: AgentName
    receiver: AgentName
    kind: MessageKind
    content: str = Field(min_length=1, max_length=2_000)
    status: ReportStatus | None = None
    # Sequence number of the message this one answers or acts on.
    reply_to: int | None = Field(default=None, ge=1)
    data: dict[str, Any] = Field(default_factory=dict)


class SupervisorTarget(StrEnum):
    CV_ANALYSIS = AgentName.CV_ANALYSIS.value
    JOB_SEARCH = AgentName.JOB_SEARCH.value
    JOB_MATCHING = AgentName.JOB_MATCHING.value
    CAREER_ADVICE = AgentName.CAREER_ADVICE.value
    COVER_LETTER = AgentName.COVER_LETTER.value
    FINISH = "finish"


class DecisionSource(StrEnum):
    # The LLM supervisor chose the target with a tool call.
    LLM = "llm"
    # Only one option was valid, or no event needed a judgement.
    POLICY = "policy"
    # The LLM failed or chose an invalid target; the policy decided.
    FALLBACK = "fallback"


class Handoff(BaseModel):
    """The Supervisor's current assignment, read by the router."""

    model_config = ConfigDict(extra="forbid")

    target: SupervisorTarget
    task: str = Field(min_length=1, max_length=2_000)
    reason: str = Field(min_length=1, max_length=1_000)
    source: DecisionSource
    # The peer message that triggered this handoff, if any.
    request_seq: int | None = None


# --------------------------------------------------------------------------
# Tools bound to the Supervisor LLM (class name = tool name).
# --------------------------------------------------------------------------
class HandoffToAgent(BaseModel):
    """Hand the next piece of work to one worker agent. Only agents listed
    as allowed in the current situation may be chosen."""

    agent: SupervisorTarget = Field(
        description="Name of the worker agent that should act next."
    )
    task: str = Field(
        min_length=1,
        max_length=600,
        description=(
            "Instruction for that agent, in Vietnamese: what to do and which "
            "message or result to take into account."
        ),
    )
    reason: str = Field(
        min_length=1,
        max_length=300,
        description="One Vietnamese sentence: why this agent acts next.",
    )


class FinishWorkflow(BaseModel):
    """Stop handing out work: the user's request is served, or no allowed
    agent can improve the answer."""

    reason: str = Field(
        min_length=1,
        max_length=300,
        description="One Vietnamese sentence: why the work is complete.",
    )


# --------------------------------------------------------------------------
# Tools bound to the Job Matching Agent's review step.
# --------------------------------------------------------------------------
class AcceptMatches(BaseModel):
    """The evaluated jobs are good enough to show the user (or a new search
    would not find better ones). Keep them."""

    reason: str = Field(
        min_length=1,
        max_length=300,
        description="One Vietnamese sentence explaining the decision.",
    )


class RequestNewJobSearch(BaseModel):
    """Send feedback to the Job Search Agent asking it to search again,
    because the evaluated jobs fit the candidate's CV poorly."""

    query: str = Field(
        min_length=1,
        max_length=300,
        description=(
            "A better search query: the role and the core skills the CV "
            "actually supports, in the language of the user's request."
        ),
    )
    reason: str = Field(
        min_length=1,
        max_length=400,
        description=(
            "Vietnamese feedback for the Job Search Agent: why the previous "
            "jobs did not fit (which requirements were missing) and what to "
            "look for instead."
        ),
    )

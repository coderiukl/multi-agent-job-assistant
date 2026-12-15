from app.graphs.recommendation.state import RecommendationState
from app.schemas.recommendation import PipelineAgent

ORCHESTRATOR_NODE = "orchestrator"
# The Orchestrator composing the answer (its AnswerComposer tool).
FINAL_NODE = "compose_answer"

NODE_BY_AGENT: dict[PipelineAgent, str] = {
    PipelineAgent.ORCHESTRATOR: ORCHESTRATOR_NODE,
    PipelineAgent.CV: "cv_agent",
    PipelineAgent.JOB_SEARCH: "job_search",
    PipelineAgent.MATCHING: "matching",
    PipelineAgent.CAREER_ADVISOR: "career_advisor",
    PipelineAgent.COVER_LETTER_WRITER: "cover_letter",
    PipelineAgent.REVIEWER: "reviewer",
}

# Workers that always report back to the Orchestrator.
WORKER_NODES: tuple[str, ...] = (
    "cv_agent",
    "job_search",
    "matching",
    "career_advisor",
    "cover_letter",
)

# Where the Orchestrator can send the run.
ORCHESTRATOR_TARGETS: tuple[str, ...] = (*WORKER_NODES, "reviewer", FINAL_NODE)

# Where the Reviewer can send the run: back to a worker with feedback, or
# back to the Orchestrator when the quality is acceptable.
REVIEWER_TARGETS: tuple[str, ...] = (
    "cv_agent",
    "job_search",
    "matching",
    "cover_letter",
    ORCHESTRATOR_NODE,
)


def route_from_orchestrator(state: RecommendationState) -> str:
    agent = state.get("next_agent")
    if agent is None:
        return FINAL_NODE
    node = NODE_BY_AGENT.get(agent, FINAL_NODE)
    return node if node in ORCHESTRATOR_TARGETS else FINAL_NODE


def route_after_review(state: RecommendationState) -> str:
    agent = state.get("next_agent") or PipelineAgent.ORCHESTRATOR
    node = NODE_BY_AGENT.get(agent, ORCHESTRATOR_NODE)
    return node if node in REVIEWER_TARGETS else ORCHESTRATOR_NODE

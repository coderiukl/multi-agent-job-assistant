from app.graphs.recommendation.state import RecommendationState
from app.schemas.recommendation import PipelineAgent

ORCHESTRATOR_NODE = "orchestrator"
FINAL_NODE = "final_recommendation"

NODE_BY_AGENT: dict[PipelineAgent, str] = {
    PipelineAgent.ORCHESTRATOR: ORCHESTRATOR_NODE,
    PipelineAgent.CV_PARSER: "cv_parser",
    PipelineAgent.CANDIDATE_PROFILER: "candidate_profiler",
    PipelineAgent.JOB_SEARCH: "job_search",
    PipelineAgent.JD_PARSER: "jd_parser",
    PipelineAgent.MATCHING: "matching",
    PipelineAgent.CV_ANALYST: "cv_analyst",
    PipelineAgent.CAREER_ADVISOR: "career_advisor",
    PipelineAgent.COVER_LETTER_WRITER: "cover_letter",
    PipelineAgent.REVIEWER: "reviewer",
    PipelineAgent.FINAL_RECOMMENDATION: FINAL_NODE,
}

# Workers that always report back to the Orchestrator.
WORKER_NODES: tuple[str, ...] = (
    "cv_parser",
    "candidate_profiler",
    "job_search",
    "jd_parser",
    "matching",
    "cv_analyst",
    "career_advisor",
    "cover_letter",
)

# Where the Orchestrator can send the run.
ORCHESTRATOR_TARGETS: tuple[str, ...] = (*WORKER_NODES, "reviewer", FINAL_NODE)

# Where the Reviewer can send the run: back to a worker, or on to the
# Final Recommendation Agent when the quality is acceptable.
REVIEWER_TARGETS: tuple[str, ...] = (
    "cv_parser",
    "job_search",
    "matching",
    "cover_letter",
    FINAL_NODE,
)


def route_from_orchestrator(state: RecommendationState) -> str:
    agent = state.get("next_agent") or PipelineAgent.FINAL_RECOMMENDATION
    node = NODE_BY_AGENT.get(agent, FINAL_NODE)
    return node if node in ORCHESTRATOR_TARGETS else FINAL_NODE


def route_after_review(state: RecommendationState) -> str:
    agent = state.get("next_agent") or PipelineAgent.FINAL_RECOMMENDATION
    node = NODE_BY_AGENT.get(agent, FINAL_NODE)
    return node if node in REVIEWER_TARGETS else FINAL_NODE

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from app.graphs.recommendation.nodes import RecommendationNodes
from app.graphs.recommendation.routing import (
    FINAL_NODE,
    ORCHESTRATOR_NODE,
    ORCHESTRATOR_TARGETS,
    REVIEWER_TARGETS,
    WORKER_NODES,
    route_after_review,
    route_from_orchestrator,
)
from app.graphs.recommendation.state import RecommendationState

# A full plan is about 12 node runs; each feedback round or agent request
# adds up to 10 more. Agent-to-agent questions run inside a node.
RECURSION_LIMIT = 150


def build_recommendation_graph(nodes: RecommendationNodes) -> CompiledStateGraph:
    """Multi-agent job assistant workflow.

    START -> orchestrator (analyse the request, plan, decide) -> {cv_agent |
    job_search | matching | career_advisor | cover_letter | reviewer}
    worker -> orchestrator -> ...                      (every report)
    reviewer -> cv_agent | job_search | matching | cover_letter  (feedback)
    reviewer -> orchestrator                           (quality ok)
    orchestrator -> compose_answer -> END              (finish)

    Inside a worker node, agents consult each other directly (the Matching
    Agent and the Cover Letter Writer ask the CV Agent, the Career Advisor
    asks the Job Search Agent); those questions and answers are posted to
    the shared message log as well.
    """
    graph = StateGraph(RecommendationState)

    graph.add_node(ORCHESTRATOR_NODE, nodes.orchestrate)
    graph.add_node("cv_agent", nodes.cv_agent)
    graph.add_node("job_search", nodes.search_jobs)
    graph.add_node("matching", nodes.match_jobs)
    graph.add_node("career_advisor", nodes.advise_career)
    graph.add_node("cover_letter", nodes.write_cover_letter)
    graph.add_node("reviewer", nodes.review)
    graph.add_node(FINAL_NODE, nodes.compose_answer)

    graph.add_edge(START, ORCHESTRATOR_NODE)
    graph.add_conditional_edges(
        ORCHESTRATOR_NODE,
        route_from_orchestrator,
        {name: name for name in ORCHESTRATOR_TARGETS},
    )
    for name in WORKER_NODES:
        graph.add_edge(name, ORCHESTRATOR_NODE)
    graph.add_conditional_edges(
        "reviewer",
        route_after_review,
        {name: name for name in REVIEWER_TARGETS},
    )
    graph.add_edge(FINAL_NODE, END)

    return graph.compile()

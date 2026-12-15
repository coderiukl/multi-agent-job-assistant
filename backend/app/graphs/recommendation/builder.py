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

# A full plan is 21 node runs; each feedback round adds up to 17 more.
RECURSION_LIMIT = 120


def build_recommendation_graph(nodes: RecommendationNodes) -> CompiledStateGraph:
    """Multi-agent job assistant workflow.

    START -> orchestrator (analyse the request, plan) -> {cv_parser |
    candidate_profiler | job_search | jd_parser | matching | cv_analyst |
    career_advisor | cover_letter} -> orchestrator -> ... -> reviewer
    reviewer -> final_recommendation -> END                     (quality ok)
    reviewer -> cv_parser | job_search | matching | cover_letter (feedback)
    orchestrator -> final_recommendation       (nothing to plan, or no budget)
    """
    graph = StateGraph(RecommendationState)

    graph.add_node(ORCHESTRATOR_NODE, nodes.orchestrate)
    graph.add_node("cv_parser", nodes.parse_cv)
    graph.add_node("candidate_profiler", nodes.profile_candidate)
    graph.add_node("job_search", nodes.search_jobs)
    graph.add_node("jd_parser", nodes.parse_job_descriptions)
    graph.add_node("matching", nodes.match_jobs)
    graph.add_node("cv_analyst", nodes.analyze_cv)
    graph.add_node("career_advisor", nodes.advise_career)
    graph.add_node("cover_letter", nodes.write_cover_letter)
    graph.add_node("reviewer", nodes.review)
    graph.add_node(FINAL_NODE, nodes.recommend)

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

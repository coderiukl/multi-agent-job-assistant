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
from app.graphs.recommendation.tracing import traced

# A full plan is about 12 node runs; each feedback round or agent request
# adds up to 10 more. Agent-to-agent questions run inside a node.
RECURSION_LIMIT = 150


def build_recommendation_graph(nodes: RecommendationNodes) -> CompiledStateGraph:
    
    graph = StateGraph(RecommendationState)

    # Each node is wrapped so the console shows when it runs, what it
    # changed in the state and who acts next (see tracing.py).
    graph.add_node(ORCHESTRATOR_NODE, traced(ORCHESTRATOR_NODE, nodes.orchestrate))
    graph.add_node("cv_agent", traced("cv_agent", nodes.cv_agent))
    graph.add_node("job_search", traced("job_search", nodes.search_jobs))
    graph.add_node("matching", traced("matching", nodes.match_jobs))
    graph.add_node("career_advisor", traced("career_advisor", nodes.advise_career))
    graph.add_node("cover_letter", traced("cover_letter", nodes.write_cover_letter))
    graph.add_node("reviewer", traced("reviewer", nodes.review))
    graph.add_node(FINAL_NODE, traced(FINAL_NODE, nodes.compose_answer))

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

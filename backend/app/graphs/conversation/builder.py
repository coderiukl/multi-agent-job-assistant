from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from app.graphs.conversation.nodes import ConversationNodes
from app.graphs.conversation.routing import (
    SINGLE_AGENT_NODES,
    SUPERVISOR_NODE,
    WORKFLOW_AGENT_NODES,
    DraftReviewRoute,
    HumanReviewRoute,
    IntentGateRoute,
    route_after_analysis,
    route_after_draft_review,
    route_after_human_review,
    route_after_supervisor,
    route_workflow_start,
)
from app.graphs.conversation.state import ConversationState
from app.schemas.agent_protocol import AgentName


def build_conversation_graph(
    nodes: ConversationNodes,
    *,
    checkpointer: BaseCheckpointSaver | None = None,
) -> CompiledStateGraph:
    """Supervisor-based multi-agent graph.

    prepare_turn -> resolve_context -> analyze_intent -> plan_workflow
    -> supervisor <-> worker agents (each worker reports back to the
    supervisor, which hands off the next task, routes requests between
    workers, or finishes) -> response -> record_assistant_message.
    """

    graph = StateGraph(ConversationState)

    # Conversation pipeline before any agent acts.
    graph.add_node("prepare_turn", nodes.prepare_turn)
    graph.add_node("record_assistant_message", nodes.record_assistant_message)
    graph.add_node("resolve_context", nodes.resolve_context)
    graph.add_node("analyze_intent", nodes.analyze_intent)
    graph.add_node("plan_workflow", nodes.create_workflow)

    # Orchestrator.
    graph.add_node(SUPERVISOR_NODE, nodes.supervise)

    # Worker agents: every node reports back to the Supervisor.
    agent = nodes.as_agent
    graph.add_node(
        "workflow_cv_analysis",
        agent(AgentName.CV_ANALYSIS, nodes.execute_workflow_cv_analysis),
    )
    graph.add_node(
        "workflow_job_search",
        agent(AgentName.JOB_SEARCH, nodes.execute_workflow_job_search),
    )
    graph.add_node(
        "workflow_job_matching",
        agent(AgentName.JOB_MATCHING, nodes.execute_workflow_job_matching),
    )
    graph.add_node(
        "workflow_career_advice",
        agent(AgentName.CAREER_ADVICE, nodes.execute_workflow_career_advice),
    )
    graph.add_node(
        "workflow_cover_letter",
        agent(AgentName.COVER_LETTER, nodes.execute_workflow_cover_letter),
    )
    graph.add_node(
        "cv_analysis", agent(AgentName.CV_ANALYSIS, nodes.execute_cv_analysis)
    )
    graph.add_node(
        "job_matching", agent(AgentName.JOB_MATCHING, nodes.execute_job_matching)
    )
    graph.add_node(
        "career_advice", agent(AgentName.CAREER_ADVICE, nodes.execute_career_advice)
    )
    graph.add_node(
        "cover_letter", agent(AgentName.COVER_LETTER, nodes.execute_cover_letter)
    )
    graph.add_node("workflow_response", nodes.build_workflow_response)

    # Non-business replies (no agent collaboration needed).
    graph.add_node("clarification", nodes.respond_clarification)
    graph.add_node("small_talk", nodes.respond_small_talk)
    graph.add_node("out_of_scope", nodes.respond_out_out_scope)
    graph.add_node("general_question", nodes.respond_general_question)

    # Human-in-the-loop.
    graph.add_node("human_review", nodes.review_before_cover_letter)
    graph.add_node("human_review_rejected", nodes.respond_human_review_rejected)
    graph.add_node("cover_letter_draft_review", nodes.review_cover_letter_draft)
    graph.add_node("cover_letter_approved", nodes.respond_cover_letter_approved)

    graph.add_edge(START, "prepare_turn")
    graph.add_edge("prepare_turn", "resolve_context")
    graph.add_edge("resolve_context", "analyze_intent")

    graph.add_conditional_edges(
        "analyze_intent",
        route_after_analysis,
        {
            IntentGateRoute.CLARIFICATION: "clarification",
            IntentGateRoute.PLAN_WORKFLOW: "plan_workflow",
        },
    )

    graph.add_conditional_edges(
        "plan_workflow",
        route_workflow_start,
        {
            name: name
            for name in (
                SUPERVISOR_NODE,
                "clarification",
                "small_talk",
                "out_of_scope",
                "general_question",
            )
        },
    )

    worker_nodes = sorted(
        {*SINGLE_AGENT_NODES.values(), *WORKFLOW_AGENT_NODES.values()}
    )
    graph.add_conditional_edges(
        SUPERVISOR_NODE,
        route_after_supervisor,
        {
            name: name
            for name in (*worker_nodes, "workflow_response", "record_assistant_message")
        },
    )

    for node_name in worker_nodes:
        if node_name != "human_review":
            graph.add_edge(node_name, SUPERVISOR_NODE)

    graph.add_conditional_edges(
        "human_review",
        route_after_human_review,
        {
            HumanReviewRoute.WORKFLOW_COVER_LETTER: "workflow_cover_letter",
            HumanReviewRoute.SINGLE_COVER_LETTER: "cover_letter",
            HumanReviewRoute.REJECTED: "human_review_rejected",
            HumanReviewRoute.NO_TARGET: "record_assistant_message",
        },
    )

    graph.add_edge("cover_letter", "cover_letter_draft_review")
    graph.add_edge("workflow_cover_letter", "cover_letter_draft_review")
    graph.add_conditional_edges(
        "cover_letter_draft_review",
        route_after_draft_review,
        {
            DraftReviewRoute.WORKFLOW_APPROVED: SUPERVISOR_NODE,
            DraftReviewRoute.SINGLE_APPROVED: "cover_letter_approved",
            DraftReviewRoute.REJECTED: "human_review_rejected",
        },
    )
    graph.add_edge("cover_letter_approved", SUPERVISOR_NODE)

    for node_name in (
        "workflow_response",
        "clarification",
        "small_talk",
        "out_of_scope",
        "general_question",
        "human_review_rejected",
    ):
        graph.add_edge(node_name, "record_assistant_message")

    graph.add_edge("record_assistant_message", END)

    return graph.compile(checkpointer=checkpointer)

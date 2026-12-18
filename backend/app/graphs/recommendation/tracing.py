"""Console trace of the graph: each node run, what it changed, who acts next.

``traced`` wraps a node function; the agents' own loops and messages are
traced where they happen (``app.agents.base``, ``PipelineOutbox.post``).
"""

import time
from collections.abc import Awaitable, Callable
from enum import Enum
from typing import Any

from pydantic import BaseModel

from app.core.agent_trace import label, short, trace
from app.graphs.recommendation.state import RecommendationState

Node = Callable[[RecommendationState], Awaitable[dict[str, Any]]]

# Keys already traced elsewhere (messages) or noise in a summary.
_SKIPPED_KEYS = {"messages", "next_agent", "analysis", "plan"}


def traced(name: str, node: Node) -> Node:
    async def run(state: RecommendationState) -> dict[str, Any]:
        trace(
            name,
            "NODE ==> vào node '%s' (bước điều phối %d)",
            name,
            state.get("steps_taken") or 0,
        )
        started = time.perf_counter()
        try:
            update = await node(state)
        except Exception as exc:
            trace(
                name,
                "NODE <== node '%s' lỗi sau %.1fs: %s: %s",
                name,
                time.perf_counter() - started,
                type(exc).__name__,
                short(exc, 200),
            )
            raise

        _trace_analysis(name, update)
        trace(
            name,
            "NODE <== rời node '%s' (%.1fs) | state cập nhật: %s%s",
            name,
            time.perf_counter() - started,
            _summarize(update) or "(không đổi)",
            _next(update),
        )
        return update

    run.__name__ = getattr(node, "__name__", name)
    return run


def _trace_analysis(name: str, update: dict[str, Any]) -> None:
    """The Orchestrator's reading of the request and its plan (first turn)."""
    analysis = update.get("analysis")
    if analysis is not None:
        goals = ", ".join(str(getattr(goal, "value", goal)) for goal in analysis.goals)
        trace(
            name,
            "PLAN phân tích yêu cầu (%s): mục tiêu=[%s] | %s | query=%r location=%r "
            "role=%r | thiếu=%s",
            analysis.source,
            goals,
            short(analysis.summary, 200),
            analysis.search_query,
            analysis.location,
            analysis.target_role,
            [str(getattr(item, "value", item)) for item in analysis.missing_inputs] or "-",
        )
    if "plan" in update:
        plan = update.get("plan") or []
        trace(
            name,
            "PLAN kế hoạch: %s",
            " -> ".join(label(agent).strip() for agent in plan) or "(trống)",
        )


def _next(update: dict[str, Any]) -> str:
    if "next_agent" not in update:
        return ""
    agent = update["next_agent"]
    if agent is None:
        return " | tiếp theo: tổng hợp câu trả lời (compose_answer)"
    return f" | tiếp theo: {label(agent).strip()}"


def _summarize(update: dict[str, Any]) -> str:
    parts: list[str] = []
    for key, value in update.items():
        if key in _SKIPPED_KEYS:
            continue
        parts.append(f"{key}={_describe(value)}")
    return ", ".join(parts)


def _describe(value: Any) -> str:
    if value is None:
        return "None"
    if isinstance(value, Enum):
        return str(value.value)
    if isinstance(value, (list, tuple, set)):
        items = list(value)
        if items and all(isinstance(item, Enum) for item in items):
            return "[" + ", ".join(str(item.value) for item in items) + "]"
        return f"{len(items)} mục"
    if isinstance(value, dict):
        return short(value, 80) if value else "{}"
    if isinstance(value, BaseModel):
        return type(value).__name__
    if isinstance(value, (str, int, float, bool)):
        return short(value, 60)
    return type(value).__name__

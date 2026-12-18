"""Console trace of the multi-agent workflow.

Every line goes to the ``app.agents.trace`` logger at INFO level, so it shows
in the backend console next to the other logs. It is meant to be read top to
bottom to follow one run:

    RUN    start / end of a user message
    NODE   a LangGraph node starts / ends (and who acts next)
    LOOP   an agent's observe -> decide -> act loop: each step, who decided
           it (LLM, rules = policy, fallback after an LLM error), the tool,
           its arguments and what it observed
    MSG    a message one agent posts to another (report, task, query,
           answer, feedback ...)

To silence the trace without touching other logs, raise the level of the
``app.agents.trace`` logger (for example to WARNING).
"""

import json
import logging
from typing import Any

trace_logger = logging.getLogger("app.agents.trace")

# How much of a long text (task, observation, message) is shown.
TEXT_LIMIT = 280
ARGS_LIMIT = 400

_LABELS: dict[str, str] = {
    "orchestrator_agent": "Orchestrator",
    "cv_agent": "CV Agent",
    "job_search_agent": "Job Search",
    "matching_agent": "Matching",
    "career_advisor_agent": "Career Advisor",
    "cover_letter_agent": "Cover Letter",
    "reviewer_agent": "Reviewer",
    "user": "User",
    "run": "RUN",
    # Graph node names.
    "orchestrator": "Orchestrator",
    "job_search": "Job Search",
    "matching": "Matching",
    "career_advisor": "Career Advisor",
    "cover_letter": "Cover Letter",
    "reviewer": "Reviewer",
    "compose_answer": "Orchestrator",
}
_LABEL_WIDTH = max(len(label) for label in _LABELS.values())


def label(agent: Any) -> str:
    """Readable, fixed-width name of an agent (enum, value or node name)."""
    key = str(getattr(agent, "value", agent))
    return _LABELS.get(key, key).ljust(_LABEL_WIDTH)


def short(value: Any, limit: int = TEXT_LIMIT) -> str:
    """One line, at most ``limit`` characters."""
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def fmt_args(args: Any, limit: int = ARGS_LIMIT) -> str:
    if not args:
        return "{}"
    try:
        text = json.dumps(args, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(args)
    return short(text, limit)


def trace(agent: Any, message: str, *args: Any) -> None:
    """Log one trace line, prefixed with the agent's name."""
    if not trace_logger.isEnabledFor(logging.INFO):
        return
    trace_logger.info("[%s] " + message, label(agent), *args)

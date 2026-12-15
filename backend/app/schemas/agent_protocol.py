"""Communication protocol between the agents of the job assistant.

Every agent posts its messages to one shared log (``PipelineMessage`` in
``app.schemas.recommendation``), which is also the trace of a run:

* ``task``     Orchestrator -> agent: do this.
* ``result``   agent -> Orchestrator: what I did and how it went.
* ``feedback`` agent -> agent: your output is not good enough, redo it.
               Sent by the Reviewer, or by a worker (Matching asks Job
               Search to search again); the Orchestrator decides whether
               the request is honoured.
* ``query``    agent -> agent: a question asked during one's own work
               (Matching asks the CV Agent whether the CV shows a skill).
* ``answer``   the reply to a ``query``.
* ``critique`` user -> agent: the user disputes an earlier answer; the
               agent checks it against the evidence and accepts or rejects it.
* ``inform``   Orchestrator -> user: what it understood and its plan.
* ``final``    Orchestrator -> user: the answer.
"""

from enum import StrEnum


class MessageKind(StrEnum):
    TASK = "task"
    RESULT = "result"
    FEEDBACK = "feedback"
    QUERY = "query"
    ANSWER = "answer"
    CRITIQUE = "critique"
    INFORM = "inform"
    FINAL = "final"


class ReportStatus(StrEnum):
    OK = "ok"
    # The agent ran but found nothing to work on (e.g. no job found).
    NO_RESULTS = "no_results"
    # The agent ran but judged its own output weak (e.g. low job fit).
    LOW_QUALITY = "low_quality"
    NEEDS_INPUT = "needs_input"
    FAILED = "failed"


class DecisionSource(StrEnum):
    # The agent's LLM chose the action with a tool call.
    LLM = "llm"
    # Only one action was valid, or no LLM is configured: the rules decided.
    POLICY = "policy"
    # The LLM failed or chose an action that is not allowed: the rules decided.
    FALLBACK = "fallback"

"""Helpers for the agents' shared message log (the blackboard).

Nodes never mutate ``state["agent_messages"]`` in place: an ``Outbox`` copies
the log, appends the node's messages with increasing sequence numbers and is
returned as the node's state update.
"""

from collections.abc import Iterable, Sequence
from typing import Any

from app.schemas.agent_protocol import (
    WORKER_AGENTS,
    AgentMessage,
    AgentName,
    MessageKind,
    ReportStatus,
)

# Worker -> worker messages that ask the receiver to act.
REQUEST_KINDS = frozenset({MessageKind.FEEDBACK, MessageKind.RESULT})


def load_messages(values: Iterable[Any] | None) -> list[AgentMessage]:
    return [AgentMessage.model_validate(value) for value in values or []]


class Outbox:
    def __init__(self, state: dict[str, Any]) -> None:
        self.messages = load_messages(state.get("agent_messages"))

    def post(
        self,
        *,
        sender: AgentName,
        receiver: AgentName,
        kind: MessageKind,
        content: str,
        status: ReportStatus | None = None,
        reply_to: int | None = None,
        data: dict[str, Any] | None = None,
    ) -> AgentMessage:
        message = AgentMessage(
            seq=len(self.messages) + 1,
            sender=sender,
            receiver=receiver,
            kind=kind,
            content=content[:2_000],
            status=status,
            reply_to=reply_to,
            data=data or {},
        )
        self.messages.append(message)
        return message

    def update(self) -> dict[str, Any]:
        return {"agent_messages": self.messages}


def open_requests(messages: Sequence[AgentMessage]) -> list[AgentMessage]:
    """Worker-to-worker requests that the Supervisor has not acted on yet.

    A request is handled once the Supervisor sends a task that replies to it,
    or lists it in ``data["declined_requests"]`` when it chose to act
    otherwise, so a declined request is not raised again.
    """
    handled: set[int] = set()
    for message in messages:
        if message.sender != AgentName.SUPERVISOR:
            continue
        if message.reply_to is not None:
            handled.add(message.reply_to)
        handled.update(message.data.get("declined_requests", []))
    return [
        message
        for message in messages
        if message.kind in REQUEST_KINDS
        and message.sender in WORKER_AGENTS
        and message.receiver in WORKER_AGENTS
        and message.receiver != message.sender
        and message.seq not in handled
    ]


def runs_by_agent(messages: Sequence[AgentMessage]) -> dict[AgentName, int]:
    """How many results each worker reported to the Supervisor this turn."""
    counts: dict[AgentName, int] = {}
    for message in messages:
        if (
            message.kind == MessageKind.RESULT
            and message.receiver == AgentName.SUPERVISOR
        ):
            counts[message.sender] = counts.get(message.sender, 0) + 1
    return counts


def last_report(messages: Sequence[AgentMessage]) -> AgentMessage | None:
    for message in reversed(messages):
        if (
            message.kind == MessageKind.RESULT
            and message.receiver == AgentName.SUPERVISOR
        ):
            return message
    return None


def latest_task_for(
    messages: Sequence[AgentMessage], agent: AgentName
) -> AgentMessage | None:
    for message in reversed(messages):
        if message.kind == MessageKind.TASK and message.receiver == agent:
            return message
    return None


def message_by_seq(
    messages: Sequence[AgentMessage], seq: int | None
) -> AgentMessage | None:
    if seq is None:
        return None
    return next((message for message in messages if message.seq == seq), None)


def format_message_log(messages: Sequence[AgentMessage], *, limit: int = 20) -> str:
    """Human-readable transcript, used in prompts and run logs."""
    if not messages:
        return "(no messages yet)"
    lines = []
    for message in messages[-limit:]:
        status = f" [{message.status.value}]" if message.status else ""
        reply = f" (re #{message.reply_to})" if message.reply_to else ""
        lines.append(
            f"#{message.seq} {message.sender.value} -> {message.receiver.value} "
            f"{message.kind.value}{status}{reply}: {message.content}"
        )
    return "\n".join(lines)

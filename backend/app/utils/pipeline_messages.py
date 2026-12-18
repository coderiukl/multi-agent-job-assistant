"""Shared message log of the recommendation workflow.

Nodes never mutate ``state["messages"]`` in place: a ``PipelineOutbox``
copies the log, appends the node's messages with increasing sequence numbers
and is returned as the node's state update.
"""

from collections.abc import Iterable, Sequence
from typing import Any

from app.core.agent_trace import label, short, trace
from app.schemas.agent_protocol import MessageKind, ReportStatus
from app.schemas.recommendation import PipelineAgent, PipelineMessage


def load_pipeline_messages(values: Iterable[Any] | None) -> list[PipelineMessage]:
    return [
        value
        if isinstance(value, PipelineMessage)
        else PipelineMessage.model_validate(value)
        for value in values or []
    ]


class PipelineOutbox:
    def __init__(self, state: dict[str, Any]) -> None:
        self.messages = load_pipeline_messages(state.get("messages"))

    def post(
        self,
        *,
        sender: PipelineAgent,
        receiver: PipelineAgent,
        kind: MessageKind,
        content: str,
        status: ReportStatus | None = None,
        reply_to: int | None = None,
        data: dict[str, Any] | None = None,
    ) -> PipelineMessage:
        message = PipelineMessage(
            seq=len(self.messages) + 1,
            sender=sender,
            receiver=receiver,
            kind=kind,
            content=(content.strip() or "(trống)")[:2_000],
            status=status,
            reply_to=reply_to,
            data=data or {},
        )
        self.messages.append(message)
        trace(
            sender,
            "MSG  #%d -> %s [%s%s]%s %s",
            message.seq,
            label(receiver).strip(),
            message.kind.value,
            f"/{message.status.value}" if message.status else "",
            f" (trả lời #{reply_to})" if reply_to else "",
            short(message.content),
        )
        return message

    def update(self) -> dict[str, Any]:
        return {"messages": self.messages}


def latest_message(
    messages: Sequence[PipelineMessage],
    *,
    receiver: PipelineAgent | None = None,
    sender: PipelineAgent | None = None,
    kinds: Iterable[MessageKind] | None = None,
) -> PipelineMessage | None:
    wanted = set(kinds) if kinds is not None else None
    for message in reversed(messages):
        if receiver is not None and message.receiver != receiver:
            continue
        if sender is not None and message.sender != sender:
            continue
        if wanted is not None and message.kind not in wanted:
            continue
        return message
    return None

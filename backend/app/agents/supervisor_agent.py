"""Supervisor agent: decides which worker agent acts next.

The intent analyzer and the rule planner propose an initial plan (which
agents the request needs). The Supervisor then runs after every worker
report: it reads the shared message log and hands the turn to the next
worker, accepts or declines requests that workers address to each other
(e.g. the Job Matching Agent's feedback to the Job Search Agent), or
finishes the workflow.

Decisions are made by an LLM with two tools (``HandoffToAgent`` and
``FinishWorkflow``) whenever there is something to judge: an open request
between workers, or a worker reporting no results / low quality / failure
(mode ``llm_on_event``), or after every report (mode ``llm_always``). When
there is nothing to judge, when only one option is valid, or when the LLM
fails or picks an option that is not allowed, a deterministic policy
decides. Every decision is bounded by a handoff budget, so the loop always
terminates.
"""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from pydantic import ValidationError

from app.prompts.supervisor import SUPERVISOR_SYSTEM_PROMPT, SUPERVISOR_TASK_TEMPLATE
from app.schemas.agent_protocol import (
    AgentMessage,
    AgentName,
    DecisionSource,
    FinishWorkflow,
    Handoff,
    HandoffToAgent,
    ReportStatus,
    SupervisorTarget,
)
from app.utils.agent_messages import format_message_log, open_requests

LOGGER = logging.getLogger(__name__)

SupervisorMode = Literal["llm_on_event", "llm_always", "rules"]

EVENT_STATUSES = frozenset(
    {ReportStatus.NO_RESULTS, ReportStatus.LOW_QUALITY, ReportStatus.FAILED}
)

DEFAULT_TASKS: dict[AgentName, str] = {
    AgentName.CV_ANALYSIS: "Đánh giá chất lượng CV của người dùng.",
    AgentName.JOB_SEARCH: (
        "Tìm việc làm theo yêu cầu và ngữ cảnh tìm kiếm của người dùng."
    ),
    AgentName.JOB_MATCHING: (
        "So khớp CV với các công việc mục tiêu và tự đánh giá kết quả."
    ),
    AgentName.CAREER_ADVICE: (
        "Tư vấn định hướng nghề nghiệp dựa trên CV, kết quả so khớp và nhận xét về CV."
    ),
    AgentName.COVER_LETTER: "Viết thư xin việc cho công việc phù hợp nhất.",
}


@dataclass(frozen=True)
class SupervisorView:
    """What the Supervisor sees of the shared state."""

    user_request: str
    planned: Sequence[AgentName]
    completed: Sequence[AgentName]
    messages: Sequence[AgentMessage]
    handoffs: int
    runs: dict[AgentName, int] = field(default_factory=dict)
    feedback_enabled: bool = True


@dataclass(frozen=True)
class SupervisorDecision:
    handoff: Handoff
    # Open requests the decision did not act on.
    declined_requests: tuple[int, ...] = ()
    llm_called: bool = False


class SupervisorAgent:
    def __init__(
        self,
        *,
        llm: BaseChatModel | None = None,
        mode: SupervisorMode = "llm_on_event",
        max_handoffs: int = 8,
        max_feedback_rounds: int = 1,
        timeout_seconds: float = 60.0,
    ) -> None:
        if max_handoffs < 1:
            raise ValueError("max_handoffs must be at least 1.")
        self._llm = llm.bind_tools([HandoffToAgent, FinishWorkflow]) if llm else None
        self._mode: SupervisorMode = mode if llm is not None else "rules"
        self._max_handoffs = max_handoffs
        self._max_feedback_rounds = max_feedback_rounds
        self._timeout_seconds = timeout_seconds

    @property
    def mode(self) -> SupervisorMode:
        return self._mode

    async def decide(self, view: SupervisorView) -> SupervisorDecision:
        requests = self._acceptable_requests(view)
        open_seqs = tuple(request.seq for request in open_requests(view.messages))
        pending = [agent for agent in view.planned if agent not in view.completed]
        options = self._options(pending, requests)

        if view.handoffs >= self._max_handoffs or not options:
            reason = (
                "Đã dùng hết số lượt điều phối cho phép."
                if options
                else "Các agent trong kế hoạch đã hoàn thành, không còn yêu cầu mở."
            )
            return SupervisorDecision(
                handoff=self._finish(reason, DecisionSource.POLICY),
                declined_requests=open_seqs,
            )

        default = self._default(pending, requests)

        if not self._should_consult(view, requests):
            return self._policy_decision(default, requests, open_seqs)

        choice = await self._ask_llm(view, pending, requests, options, default)
        if choice is None:
            return self._policy_decision(
                default, requests, open_seqs, source=DecisionSource.FALLBACK
            )

        handoff = choice
        request_seq = self._request_for(handoff.target, requests)
        if request_seq is not None:
            handoff = handoff.model_copy(update={"request_seq": request_seq})
        declined = tuple(seq for seq in open_seqs if seq != request_seq)
        return SupervisorDecision(
            handoff=handoff, declined_requests=declined, llm_called=True
        )

    # ------------------------------------------------------------------
    def _acceptable_requests(self, view: SupervisorView) -> list[AgentMessage]:
        if not view.feedback_enabled:
            return []
        accepted: list[AgentMessage] = []
        for request in open_requests(view.messages):
            # A worker may re-run at most max_feedback_rounds times.
            if view.runs.get(request.receiver, 0) > self._max_feedback_rounds:
                continue
            if request.receiver in {r.receiver for r in accepted}:
                continue
            accepted.append(request)
        return accepted

    @staticmethod
    def _options(
        pending: Sequence[AgentName], requests: Sequence[AgentMessage]
    ) -> list[SupervisorTarget]:
        agents: list[AgentName] = [request.receiver for request in requests]
        agents += [agent for agent in pending if agent not in agents]
        # The cover letter needs every other result and a human review: it is
        # only offered once nothing else is left.
        if AgentName.COVER_LETTER in agents and len(agents) > 1:
            agents.remove(AgentName.COVER_LETTER)
        return [SupervisorTarget(agent.value) for agent in agents]

    @staticmethod
    def _default(
        pending: Sequence[AgentName], requests: Sequence[AgentMessage]
    ) -> SupervisorTarget:
        if requests:
            return SupervisorTarget(requests[0].receiver.value)
        remaining = [agent for agent in pending if agent != AgentName.COVER_LETTER]
        agent = remaining[0] if remaining else pending[0]
        return SupervisorTarget(agent.value)

    def _should_consult(
        self, view: SupervisorView, requests: Sequence[AgentMessage]
    ) -> bool:
        if self._llm is None or self._mode == "rules":
            return False
        if self._mode == "llm_always":
            return len(view.planned) > 1 or bool(requests)
        report = next(
            (
                message
                for message in reversed(view.messages)
                if message.receiver == AgentName.SUPERVISOR
            ),
            None,
        )
        return bool(requests) or (
            report is not None and report.status in EVENT_STATUSES
        )

    def _policy_decision(
        self,
        target: SupervisorTarget,
        requests: Sequence[AgentMessage],
        open_seqs: tuple[int, ...],
        *,
        source: DecisionSource = DecisionSource.POLICY,
    ) -> SupervisorDecision:
        request_seq = self._request_for(target, requests)
        request = next((r for r in requests if r.seq == request_seq), None)
        agent = AgentName(target.value)
        if request is not None:
            task = (
                f"Xử lý yêu cầu #{request.seq} từ {request.sender.value}: "
                f"{request.content}"
            )
            reason = f"{request.sender.value} yêu cầu {agent.value} thực hiện lại."
        else:
            task = DEFAULT_TASKS[agent]
            reason = "Bước tiếp theo trong kế hoạch."
        return SupervisorDecision(
            handoff=Handoff(
                target=target,
                task=task[:2_000],
                reason=reason,
                source=source,
                request_seq=request_seq,
            ),
            declined_requests=tuple(seq for seq in open_seqs if seq != request_seq),
        )

    @staticmethod
    def _request_for(
        target: SupervisorTarget, requests: Sequence[AgentMessage]
    ) -> int | None:
        if target == SupervisorTarget.FINISH:
            return None
        return next((r.seq for r in requests if r.receiver.value == target.value), None)

    @staticmethod
    def _finish(reason: str, source: DecisionSource) -> Handoff:
        return Handoff(
            target=SupervisorTarget.FINISH,
            task="Tổng hợp kết quả và trả lời người dùng.",
            reason=reason,
            source=source,
        )

    async def _ask_llm(
        self,
        view: SupervisorView,
        pending: Sequence[AgentName],
        requests: Sequence[AgentMessage],
        options: Sequence[SupervisorTarget],
        default: SupervisorTarget,
    ) -> Handoff | None:
        assert self._llm is not None
        allowed = [*options, SupervisorTarget.FINISH]
        prompt = SUPERVISOR_TASK_TEMPLATE.format(
            user_request=view.user_request[:1_500],
            plan=", ".join(agent.value for agent in view.planned) or "(none)",
            completed=", ".join(agent.value for agent in view.completed) or "(none)",
            pending=", ".join(agent.value for agent in pending) or "(none)",
            handoffs=view.handoffs,
            max_handoffs=self._max_handoffs,
            message_log=format_message_log(view.messages),
            requests=(
                "\n".join(
                    f"#{r.seq} {r.sender.value} -> {r.receiver.value}: {r.content}"
                    for r in requests
                )
                or "(none)"
            ),
            options=", ".join(option.value for option in allowed),
            default=default.value,
        )
        try:
            response = await asyncio.wait_for(
                self._llm.ainvoke(
                    [
                        SystemMessage(content=SUPERVISOR_SYSTEM_PROMPT),
                        HumanMessage(content=prompt),
                    ]
                ),
                timeout=self._timeout_seconds,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.warning(
                "Supervisor LLM decision failed; using policy",
                extra={"error_type": type(exc).__name__},
            )
            return None

        if not isinstance(response, AIMessage) or not response.tool_calls:
            return None

        call = response.tool_calls[0]
        args = call.get("args") or {}
        try:
            if call.get("name") == FinishWorkflow.__name__:
                finish = FinishWorkflow.model_validate(args)
                return self._finish(finish.reason, DecisionSource.LLM)
            if call.get("name") == HandoffToAgent.__name__:
                action = HandoffToAgent.model_validate(args)
            else:
                return None
        except ValidationError:
            return None

        if action.agent not in options:
            LOGGER.warning(
                "Supervisor chose an agent that is not allowed; using policy",
                extra={"agent": action.agent.value},
            )
            return None

        return Handoff(
            target=action.agent,
            task=action.task,
            reason=action.reason,
            source=DecisionSource.LLM,
        )

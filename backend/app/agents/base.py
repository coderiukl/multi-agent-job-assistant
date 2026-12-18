"""What makes a component of this system an agent, and the loop they share.

A component is called an agent only when it meets all four criteria below.
Components that do one thing with one LLM call (extract a CV, score a match,
write a draft) are tools in ``app.tools``; agents call them.

1. Goal: it owns one goal and reports whether it reached it.
2. Decision: an LLM chooses its next action, with a tool call, whenever at
   least two actions are possible.
3. Action: its actions are tools, or messages to other agents (a question
   to answer, work to redo).
4. Loop: it observes the result of each action and decides again, within a
   step budget, until it chooses an action that ends its turn.

``run_tool_loop`` implements criteria 2-4 for the worker agents. When no LLM
is configured, or the LLM fails, answers without a valid tool call, or picks
an action that is not available, the agent's rules (its ``policy``) decide
from then on, so a turn always ends. Every step records who decided it
(``DecisionSource``), which is what the trace and the tests check.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from pydantic import BaseModel, ValidationError

from app.core.agent_trace import fmt_args, short, trace
from app.schemas.agent_protocol import DecisionSource

logger = logging.getLogger(__name__)


class ActionRejected(Exception):
    """An action whose arguments are valid but cannot be carried out (an
    unknown job ref, a budget used up). The message is shown to the LLM as
    the observation so it can choose again."""


@dataclass(frozen=True)
class ToolSpec:
    """One action an agent can take. The class name of ``schema`` is the
    tool name the LLM sees; its docstring and field descriptions are the
    tool description. A tool without ``run`` ends the agent's turn.

    ``check`` (tools that end the turn only) raises ``ActionRejected`` when
    the arguments cannot end it (a target that is not allowed): the LLM
    sees why and chooses again."""

    schema: type[BaseModel]
    run: Callable[[Any], Awaitable[str]] | None = None
    check: Callable[[Any], None] | None = None

    @property
    def name(self) -> str:
        return self.schema.__name__

    @property
    def terminal(self) -> bool:
        return self.run is None


@dataclass
class LoopStep:
    action: str
    args: dict[str, Any]
    source: DecisionSource
    observation: str | None = None


@dataclass
class LoopOutcome:
    """How a turn ended: the terminal action, its arguments and every step."""

    action: str
    args: Any
    steps: list[LoopStep] = field(default_factory=list)
    llm_calls: int = 0

    @property
    def source(self) -> DecisionSource:
        return self.steps[-1].source if self.steps else DecisionSource.POLICY

    def trace(self) -> list[dict[str, str]]:
        """Compact trace for the message log: action and who chose it."""
        return [{"action": step.action, "source": step.source.value} for step in self.steps]


# The policy picks an action from the available ones, given the steps so far.
Policy = Callable[[Sequence[ToolSpec], Sequence[LoopStep]], tuple[str, BaseModel]]


async def run_tool_loop(
    *,
    llm: BaseChatModel | None,
    system_prompt: str,
    task: str,
    tools: Callable[[], Sequence[ToolSpec]],
    policy: Policy,
    max_steps: int,
    timeout_seconds: float = 60.0,
    agent_name: str = "agent",
    min_choices: int = 2,
) -> LoopOutcome:
    """Observe -> decide -> act until a terminal action or the step budget.

    ``tools`` is called before every decision, because what an agent may do
    changes as it works (a budget runs out, a job gets verified). On the last
    step only terminal tools are offered, so the loop always ends.

    ``min_choices`` is how many tools make a choice the LLM decides; 1 when a
    single tool holds the choice in its arguments (the Orchestrator's
    ``HandoffToAgent`` picks one of several agents).
    """
    if max_steps < 1:
        raise ValueError("max_steps must be at least 1.")

    messages: list[BaseMessage] = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=task),
    ]
    steps: list[LoopStep] = []
    use_llm = llm is not None
    llm_calls = 0
    started = time.perf_counter()
    trace(
        agent_name,
        "LOOP > bắt đầu lượt (tối đa %d bước, %s) | nhiệm vụ: %s",
        max_steps,
        "có LLM" if use_llm else "không có LLM, luật quyết định",
        short(task),
    )

    def finish(outcome: LoopOutcome) -> LoopOutcome:
        trace(
            agent_name,
            "LOOP < kết thúc lượt bằng %s %s (%d bước, %d lần gọi LLM, %.1fs)",
            outcome.action,
            fmt_args(outcome.steps[-1].args if outcome.steps else {}),
            len(outcome.steps),
            outcome.llm_calls,
            time.perf_counter() - started,
        )
        return outcome

    for index in range(max_steps):
        available = list(tools())
        if index == max_steps - 1:
            available = [spec for spec in available if spec.terminal] or available
        if not available:
            raise RuntimeError(f"{agent_name} has no action available.")
        by_name = {spec.name: spec for spec in available}

        choice: tuple[str, BaseModel, str] | None = None
        source = DecisionSource.POLICY
        decided_in = 0.0
        # The LLM decides only when there is a real choice.
        if use_llm and len(available) >= min_choices:
            assert llm is not None
            llm_calls += 1
            asked = time.perf_counter()
            choice = await _ask_llm(
                llm, messages, available, timeout_seconds, agent_name
            )
            decided_in = time.perf_counter() - asked
            if choice is None:
                use_llm = False
                source = DecisionSource.FALLBACK
            else:
                source = DecisionSource.LLM

        if choice is None:
            name, args = policy(available, steps)
            if name not in by_name:
                raise RuntimeError(f"{agent_name} policy chose unavailable {name}.")
            call_id = None
        else:
            name, args, call_id = choice

        spec = by_name[name]
        arguments = args.model_dump(mode="json")
        trace(
            agent_name,
            "LOOP   bước %d/%d | %s chọn %s%s %s | lựa chọn: %s",
            index + 1,
            max_steps,
            _DECIDER[source],
            name,
            f" ({decided_in:.1f}s)" if source is DecisionSource.LLM else "",
            fmt_args(arguments),
            ", ".join(by_name),
        )
        if spec.terminal:
            rejection = _check(spec, args)
            if rejection is None:
                steps.append(LoopStep(name, arguments, source))
                return finish(
                    LoopOutcome(action=name, args=args, steps=steps, llm_calls=llm_calls)
                )
            if call_id is None:
                raise RuntimeError(f"{agent_name} policy chose a rejected {name}.")
            observation = f"Rejected: {rejection}"
            trace(agent_name, "LOOP     -> bị từ chối: %s", short(rejection))
            steps.append(LoopStep(name, arguments, source, observation))
            messages.append(ToolMessage(content=observation, tool_call_id=call_id))
            if index < max_steps - 1:
                continue
            # No step left to choose again: the rules end the turn.
            name, args = policy(available, steps)
            if name not in by_name or _check(by_name[name], args) is not None:
                raise RuntimeError(f"{agent_name} policy chose unavailable {name}.")
            steps.append(
                LoopStep(name, args.model_dump(mode="json"), DecisionSource.FALLBACK)
            )
            return finish(
                LoopOutcome(action=name, args=args, steps=steps, llm_calls=llm_calls)
            )

        assert spec.run is not None
        acted = time.perf_counter()
        try:
            observation = await spec.run(args)
        except ActionRejected as exc:
            observation = f"Rejected: {exc}"
        trace(
            agent_name,
            "LOOP     -> quan sát (%.1fs): %s",
            time.perf_counter() - acted,
            short(observation),
        )
        steps.append(LoopStep(name, arguments, source, observation))

        if call_id is not None:
            messages.append(ToolMessage(content=observation, tool_call_id=call_id))
        elif use_llm:
            # The rules acted (only one option): keep the LLM informed.
            messages.append(HumanMessage(content=f"[{name}] {observation}"))

    raise RuntimeError(f"{agent_name} ended without a terminal action.")


# Who chose a step, as the trace shows it.
_DECIDER: dict[DecisionSource, str] = {
    DecisionSource.LLM: "LLM",
    DecisionSource.POLICY: "luật (policy)",
    DecisionSource.FALLBACK: "luật (fallback do LLM lỗi)",
}


def _check(spec: ToolSpec, args: BaseModel) -> str | None:
    """Why a terminal action cannot end the turn, or None when it can."""
    if spec.check is None:
        return None
    try:
        spec.check(args)
    except ActionRejected as exc:
        return str(exc)
    return None


async def _ask_llm(
    llm: BaseChatModel,
    messages: list[BaseMessage],
    available: Sequence[ToolSpec],
    timeout_seconds: float,
    agent_name: str,
) -> tuple[str, BaseModel, str] | None:
    by_name = {spec.name: spec for spec in available}
    try:
        bound = llm.bind_tools([spec.schema for spec in available])
        response = await asyncio.wait_for(
            bound.ainvoke(messages), timeout=timeout_seconds
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "Agent LLM decision failed; the rules decide",
            extra={"agent": agent_name, "error_type": type(exc).__name__},
        )
        trace(
            agent_name,
            "LOOP     LLM lỗi (%s: %s); luật quyết định phần còn lại của lượt",
            type(exc).__name__,
            short(exc, 160),
        )
        return None

    if not isinstance(response, AIMessage) or not response.tool_calls:
        trace(
            agent_name,
            "LOOP     LLM trả lời không kèm tool call; luật quyết định: %s",
            short(getattr(response, "content", "")),
        )
        return None
    call = response.tool_calls[0]
    spec = by_name.get(call.get("name") or "")
    if spec is None:
        logger.warning(
            "Agent LLM chose an unavailable action; the rules decide",
            extra={"agent": agent_name, "action": call.get("name")},
        )
        return None
    try:
        args = spec.schema.model_validate(call.get("args") or {})
    except ValidationError as exc:
        trace(
            agent_name,
            "LOOP     LLM gọi %s với tham số sai (%d lỗi); luật quyết định",
            spec.name,
            exc.error_count(),
        )
        return None

    call_id = call.get("id") or f"{spec.name}-{len(messages)}"
    # Keep only the call that is carried out, so every tool call in the
    # conversation has its tool message.
    messages.append(
        AIMessage(
            content=response.content,
            tool_calls=[{**call, "id": call_id}],
        )
    )
    return spec.name, args, call_id

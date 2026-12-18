"""Conversations with the job assistant.

Every user message starts one run of the multi-agent workflow. A run can
take minutes (several LLM calls per agent), so it executes in the
background: ``start`` returns at once and the client polls ``get``, which
shows the Orchestrator's plan, which agent is working, the agents' message
log and, at the end, the answer. Runs of one conversation share a thread
id; a new message sees the earlier turns, the previous answer (so the user
can dispute it), the jobs shown last and the CV attached earlier. Runs are
persisted per user.
"""

import asyncio
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from langgraph.graph.state import CompiledStateGraph

from app.core.agent_trace import short, trace
from app.core.exceptions import AppException, ResourceNotFoundException
from app.graphs.recommendation import RECURSION_LIMIT
from app.repositories.cv import CVRepository
from app.repositories.ownership import OwnershipRepository
from app.repositories.recommendation_run import RecommendationRunRepository
from app.schemas.agent_protocol import MessageKind
from app.schemas.cv_profile import CVProfile
from app.schemas.recommendation import (
    WORKFLOW_AGENTS,
    AgentStep,
    AgentStepStatus,
    AssistantMessageRequest,
    ConversationData,
    ConversationSummary,
    ApprovedLetter,
    ConversationTurn,
    FinalRecommendation,
    JobPosting,
    PipelineAgent,
    PipelineMessage,
    RecommendationRunData,
    RecommendationRunStatus,
    RequestAnalysis,
    utc_now,
)
from app.services.cv_processing import CVProcessingService
from app.services.storage import StorageService
from app.utils.pipeline_messages import load_pipeline_messages

logger = logging.getLogger(__name__)

ACTIVE_STATUSES = frozenset(
    {RecommendationRunStatus.QUEUED, RecommendationRunStatus.RUNNING}
)
# Messages that show an agent has worked: reports, requests to another
# agent, and answers to another agent's question or to the user's critique.
REPORT_KINDS = frozenset(
    {
        MessageKind.RESULT,
        MessageKind.FINAL,
        MessageKind.FEEDBACK,
        MessageKind.ANSWER,
    }
)
HISTORY_TURNS = 4
TITLE_CHARS = 60


class StoredCVReparser:
    """Lets the CV Agent read the uploaded file again."""

    def __init__(self, *, storage: StorageService, processing: CVProcessingService):
        self._storage = storage
        self._processing = processing

    async def reparse(self, cv_id: str, *, feedback: str | None) -> CVProfile | None:
        stored = await self._storage.get_stored(cv_id)
        if stored is None:
            return None
        return await self._processing.parse_stored(stored, feedback=feedback)


def build_steps(
    messages: Sequence[PipelineMessage],
    current: PipelineAgent | None,
    *,
    active: bool,
    plan: Sequence[PipelineAgent] | None = None,
) -> list[AgentStep]:
    """Progress of every agent, derived from the message log. Once the
    Orchestrator has planned (``plan`` is not None), agents outside the plan
    are skipped, unless another agent consulted them. ``current`` None while
    the run is active means the Orchestrator is composing the answer."""
    if active and current is None:
        current = PipelineAgent.ORCHESTRATOR
    steps: list[AgentStep] = []
    for agent in WORKFLOW_AGENTS:
        if agent == PipelineAgent.ORCHESTRATOR:
            reports = [
                message
                for message in messages
                if message.sender == agent
                and message.kind in (MessageKind.TASK, MessageKind.FINAL)
            ]
        else:
            reports = [
                message
                for message in messages
                if message.sender == agent and message.kind in REPORT_KINDS
            ]
        if active and agent == current:
            status = AgentStepStatus.RUNNING
        elif reports:
            status = AgentStepStatus.DONE
        elif (
            plan is not None
            and agent != PipelineAgent.ORCHESTRATOR
            and agent not in plan
        ):
            status = AgentStepStatus.SKIPPED
        else:
            status = AgentStepStatus.PENDING
        last = reports[-1] if reports else None
        steps.append(
            AgentStep(
                agent=agent,
                status=status,
                runs=len(reports),
                last_report=last.content if last else None,
                last_status=last.status if last else None,
            )
        )
    return steps


@dataclass
class _LiveRun:
    user_id: UUID
    data: RecommendationRunData
    history: list[ConversationTurn]
    previous_jobs: list[JobPosting]
    previous_result: FinalRecommendation | None = None
    approved_letters: list[ApprovedLetter] | None = None
    task: asyncio.Task[None] | None = None


def _known_plan(run: RecommendationRunData) -> list[PipelineAgent] | None:
    # The plan is known once the Orchestrator has set the goals.
    return run.plan if run.goals else None


def conversation_title(runs: Sequence[RecommendationRunData]) -> str:
    message = next((run.message for run in runs if run.message.strip()), "")
    title = " ".join(message.split())
    if not title:
        return "Phân tích CV"
    return title if len(title) <= TITLE_CHARS else title[: TITLE_CHARS - 1] + "…"


def conversation_context(
    runs: Sequence[RecommendationRunData],
) -> tuple[
    list[ConversationTurn], list[JobPosting], str | None, FinalRecommendation | None
]:
    """What a new message inherits from the earlier turns: the last
    exchanges, the jobs shown most recently, the CV attached last and the
    previous answer (which the user may dispute)."""
    answered = [run for run in runs if run.result is not None]
    history = [
        ConversationTurn(
            user=run.message or "(gửi CV)",
            assistant=run.result.answer,  # type: ignore[union-attr]
        )
        for run in answered[-HISTORY_TURNS:]
    ]
    previous_jobs = next(
        (
            list(run.result.job_postings)  # type: ignore[union-attr]
            for run in reversed(answered)
            if run.result.job_postings  # type: ignore[union-attr]
        ),
        [],
    )
    cv_id = next((run.cv_id for run in reversed(runs) if run.cv_id), None)
    previous_result = answered[-1].result if answered else None
    return history, previous_jobs, cv_id, previous_result


def approved_letters(runs: Sequence[RecommendationRunData]) -> list[ApprovedLetter]:
    """The cover letters the user approved in the conversation, oldest first,
    so the Orchestrator knows which version the user settled on."""
    letters: list[ApprovedLetter] = []
    for run in runs:
        result = run.result
        if (
            run.cover_letter_approved_at is None
            or result is None
            or result.cover_letter is None
            or result.cover_letter_job is None
        ):
            continue
        letters.append(
            ApprovedLetter(
                run_id=run.run_id,
                job=result.cover_letter_job,
                subject=result.cover_letter.subject,
                approved_at=run.cover_letter_approved_at,
            )
        )
    return letters


class RecommendationRunService:
    def __init__(
        self,
        *,
        graph: CompiledStateGraph,
        repository: RecommendationRunRepository,
        timeout_seconds: float = 900.0,
        max_active_runs_per_user: int = 1,
    ) -> None:
        self._graph = graph
        self._repository = repository
        self._timeout_seconds = timeout_seconds
        self._max_active_runs_per_user = max_active_runs_per_user
        self._live: dict[UUID, _LiveRun] = {}

    async def start(
        self,
        *,
        user_id: UUID,
        message: str,
        cv_id: str | None = None,
        thread_id: UUID | None = None,
    ) -> RecommendationRunData:
        active = [
            live
            for live in self._live.values()
            if live.user_id == user_id and live.data.status in ACTIVE_STATUSES
        ]
        if len(active) >= self._max_active_runs_per_user or any(
            live.data.conversation_id == thread_id for live in active
        ):
            raise AppException(
                status_code=409,
                code="ASSISTANT_BUSY",
                message="Trợ lý đang trả lời tin nhắn trước. Vui lòng đợi một chút.",
            )

        earlier: list[RecommendationRunData] = []
        if thread_id is not None:
            earlier = await self._thread_runs(user_id, thread_id)
            if not earlier:
                raise ResourceNotFoundException(
                    resource="Conversation", identifier=thread_id
                )
        history, previous_jobs, earlier_cv, previous_result = conversation_context(
            earlier
        )

        data = RecommendationRunData(
            run_id=uuid4(),
            thread_id=thread_id or uuid4(),
            message=message,
            cv_id=cv_id or earlier_cv,
            status=RecommendationRunStatus.QUEUED,
            current_agent=PipelineAgent.ORCHESTRATOR,
            steps=build_steps([], PipelineAgent.ORCHESTRATOR, active=True),
        )
        live = _LiveRun(
            user_id=user_id,
            data=data,
            history=history,
            previous_jobs=previous_jobs,
            previous_result=previous_result,
            approved_letters=approved_letters(earlier),
        )
        self._live[data.run_id] = live
        await self._repository.save(user_id=user_id, run=data)
        live.task = asyncio.create_task(
            self._execute(live), name=f"assistant-run-{data.run_id}"
        )
        return data

    async def get(self, *, user_id: UUID, run_id: UUID) -> RecommendationRunData:
        live = self._live.get(run_id)
        if live is not None:
            if live.user_id != user_id:
                raise ResourceNotFoundException(
                    resource="Recommendation run", identifier=run_id
                )
            return live.data

        stored = await self._repository.get(run_id)
        if stored is None or stored.user_id != user_id:
            raise ResourceNotFoundException(
                resource="Recommendation run", identifier=run_id
            )
        return self._settle_orphan(stored.run)

    async def approve_cover_letter(
        self, *, user_id: UUID, run_id: UUID
    ) -> RecommendationRunData:
        """Record that the user approved the cover letter of a finished
        answer. Approving again keeps the first time."""
        run = await self.get(user_id=user_id, run_id=run_id)
        if (
            run.status != RecommendationRunStatus.COMPLETED
            or run.result is None
            or run.result.cover_letter is None
        ):
            raise AppException(
                status_code=409,
                code="COVER_LETTER_NOT_AVAILABLE",
                message="Câu trả lời này không có thư ứng tuyển để duyệt.",
            )
        if run.cover_letter_approved_at is not None:
            return run
        now = utc_now()
        approved = run.model_copy(
            update={"cover_letter_approved_at": now, "updated_at": now}
        )
        await self._repository.save(user_id=user_id, run=approved)
        live = self._live.get(run_id)
        if live is not None:
            live.data = approved
        return approved

    async def list_conversations(
        self, *, user_id: UUID, limit: int = 30
    ) -> list[ConversationSummary]:
        threads: dict[UUID, list[RecommendationRunData]] = {}
        for run in await self._user_runs(user_id):
            threads.setdefault(run.conversation_id, []).append(run)
        summaries = [
            self._summarize(thread_id, runs) for thread_id, runs in threads.items()
        ]
        summaries.sort(key=lambda item: item.updated_at, reverse=True)
        return summaries[:limit]

    async def get_conversation(
        self, *, user_id: UUID, thread_id: UUID
    ) -> ConversationData:
        runs = await self._thread_runs(user_id, thread_id)
        if not runs:
            raise ResourceNotFoundException(
                resource="Conversation", identifier=thread_id
            )
        summary = self._summarize(thread_id, runs)
        return ConversationData(**summary.model_dump(), runs=runs)

    async def delete_conversation(self, *, user_id: UUID, thread_id: UUID) -> None:
        runs = await self._thread_runs(user_id, thread_id)
        if not runs:
            raise ResourceNotFoundException(
                resource="Conversation", identifier=thread_id
            )
        for run_id, live in list(self._live.items()):
            if live.user_id == user_id and live.data.conversation_id == thread_id:
                if live.task is not None and not live.task.done():
                    live.task.cancel()
                    await asyncio.gather(live.task, return_exceptions=True)
                self._live.pop(run_id, None)
        await self._repository.delete_thread(user_id=user_id, thread_id=thread_id)

    async def delete_for_cv(self, *, user_id: UUID, cv_id: str) -> list[UUID]:
        """Delete the runs that used the CV; returns their conversations."""
        threads = [
            run.conversation_id
            for run in await self._user_runs(user_id)
            if run.cv_id == cv_id
        ]
        for run_id, live in list(self._live.items()):
            if live.user_id == user_id and live.data.cv_id == cv_id:
                if live.task is not None and not live.task.done():
                    live.task.cancel()
                    await asyncio.gather(live.task, return_exceptions=True)
                self._live.pop(run_id, None)
        await self._repository.delete_for_cv(user_id=user_id, cv_id=cv_id)
        return list(dict.fromkeys(threads))

    async def close(self) -> None:
        tasks = [
            live.task
            for live in self._live.values()
            if live.task is not None and not live.task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------------
    async def _user_runs(self, user_id: UUID) -> list[RecommendationRunData]:
        runs = {
            run.run_id: self._settle_orphan(run)
            for run in await self._repository.list_for_user(user_id)
        }
        for live in self._live.values():
            if live.user_id == user_id:
                runs[live.data.run_id] = live.data
        return sorted(runs.values(), key=lambda run: run.created_at)

    async def _thread_runs(
        self, user_id: UUID, thread_id: UUID
    ) -> list[RecommendationRunData]:
        return [
            run
            for run in await self._user_runs(user_id)
            if run.conversation_id == thread_id
        ]

    @staticmethod
    def _summarize(
        thread_id: UUID, runs: Sequence[RecommendationRunData]
    ) -> ConversationSummary:
        return ConversationSummary(
            thread_id=thread_id,
            title=conversation_title(runs),
            cv_id=next((run.cv_id for run in reversed(runs) if run.cv_id), None),
            turns=len(runs),
            last_status=runs[-1].status,
            created_at=runs[0].created_at,
            updated_at=max(run.updated_at for run in runs),
        )

    async def _execute(self, live: _LiveRun) -> None:
        run = live.data
        state: dict[str, Any] = {
            "run_id": str(run.run_id),
            "request": run.message,
            "cv_id": run.cv_id,
            "history": live.history,
            "previous_jobs": live.previous_jobs,
            "previous_result": live.previous_result,
            "approved_letters": live.approved_letters or [],
        }
        self._set(live, status=RecommendationRunStatus.RUNNING)
        started = time.perf_counter()
        trace(
            "run",
            "RUN  ===== bắt đầu run %s | CV: %s | %d lượt hội thoại trước | tin nhắn: %s",
            run.run_id,
            run.cv_id or "không có",
            len(live.history or []),
            short(run.message),
        )
        try:
            async with asyncio.timeout(self._timeout_seconds):
                async for values in self._graph.astream(
                    state,
                    config={"recursion_limit": RECURSION_LIMIT},
                    stream_mode="values",
                ):
                    self._apply(live, values)
            if live.data.result is None:
                raise RuntimeError("The workflow ended without an answer.")
            self._set(
                live,
                status=RecommendationRunStatus.COMPLETED,
                current_agent=None,
                completed_at=utc_now(),
            )
        except asyncio.CancelledError:
            self._fail(live, "RUN_CANCELLED", "Tin nhắn đã bị hủy.")
            await self._persist(live)
            raise
        except TimeoutError:
            self._fail(
                live,
                "RUN_TIMEOUT",
                "Trợ lý xử lý quá thời gian cho phép. Vui lòng thử lại.",
            )
        except AppException as exc:
            self._fail(live, exc.code, exc.message)
        except Exception as exc:
            logger.exception(
                "Assistant run failed",
                extra={"run_id": str(run.run_id), "error_type": type(exc).__name__},
            )
            self._fail(
                live,
                "RUN_FAILED",
                "Không thể trả lời tin nhắn này. Vui lòng thử lại sau.",
            )

        trace(
            "run",
            "RUN  ===== kết thúc run %s: %s sau %.1fs",
            run.run_id,
            getattr(live.data.status, "value", live.data.status),
            time.perf_counter() - started,
        )
        if await self._persist(live):
            self._live.pop(run.run_id, None)

    def _apply(self, live: _LiveRun, values: Mapping[str, Any]) -> None:
        messages = load_pipeline_messages(values.get("messages"))
        current = values.get("next_agent")
        result = values.get("final_recommendation")
        if result is not None and not isinstance(result, FinalRecommendation):
            result = FinalRecommendation.model_validate(result)
        changes: dict[str, Any] = {
            "messages": messages,
            "current_agent": current,
            "result": result,
        }
        analysis = values.get("analysis")
        if analysis is not None:
            if not isinstance(analysis, RequestAnalysis):
                analysis = RequestAnalysis.model_validate(analysis)
            changes["goals"] = list(analysis.goals)
            changes["plan"] = [PipelineAgent(step) for step in values.get("plan") or []]
        self._set(live, **changes)

    def _set(self, live: _LiveRun, **changes: Any) -> None:
        data = live.data.model_copy(update={**changes, "updated_at": utc_now()})
        active = data.status in ACTIVE_STATUSES
        live.data = data.model_copy(
            update={
                "steps": build_steps(
                    data.messages,
                    data.current_agent if active else None,
                    active=active,
                    plan=_known_plan(data),
                )
            }
        )

    def _fail(self, live: _LiveRun, code: str, message: str) -> None:
        self._set(
            live,
            status=RecommendationRunStatus.FAILED,
            current_agent=None,
            error_code=code,
            error_message=message,
            completed_at=utc_now(),
        )

    async def _persist(self, live: _LiveRun) -> bool:
        try:
            await self._repository.save(user_id=live.user_id, run=live.data)
            return True
        except Exception:
            logger.exception(
                "Recommendation run could not be persisted",
                extra={"run_id": str(live.data.run_id)},
            )
            return False

    def _settle_orphan(self, run: RecommendationRunData) -> RecommendationRunData:
        """A stored run that is still 'running' but not live in this process
        was interrupted (e.g. by a server restart)."""
        if run.status not in ACTIVE_STATUSES or run.run_id in self._live:
            return run
        return run.model_copy(
            update={
                "status": RecommendationRunStatus.FAILED,
                "current_agent": None,
                "error_code": "RUN_INTERRUPTED",
                "error_message": "Tin nhắn bị gián đoạn. Vui lòng gửi lại.",
                "steps": build_steps(
                    run.messages, None, active=False, plan=_known_plan(run)
                ),
            }
        )


class AuthorizedRecommendationService:
    def __init__(
        self,
        *,
        user_id: UUID,
        runs: RecommendationRunService,
        ownership: OwnershipRepository,
        cv_repository: CVRepository,
    ) -> None:
        self._user_id = user_id
        self._runs = runs
        self._ownership = ownership
        self._cv_repository = cv_repository

    async def send(self, request: AssistantMessageRequest) -> RecommendationRunData:
        message = request.message.strip()
        if not message and request.cv_id is None:
            raise AppException(
                status_code=422,
                code="EMPTY_MESSAGE",
                message="Hãy nhập tin nhắn hoặc đính kèm CV.",
            )
        if request.cv_id is not None:
            await self._ownership.require_cv(cv_id=request.cv_id, user_id=self._user_id)
            if await self._cv_repository.get(request.cv_id) is None:
                raise AppException(
                    status_code=409,
                    code="CV_NOT_READY",
                    message="CV chưa được xử lý xong. Vui lòng đợi rồi thử lại.",
                )
        return await self._runs.start(
            user_id=self._user_id,
            message=message,
            cv_id=request.cv_id,
            thread_id=request.thread_id,
        )

    async def get(self, run_id: UUID) -> RecommendationRunData:
        return await self._runs.get(user_id=self._user_id, run_id=run_id)

    async def approve_cover_letter(self, run_id: UUID) -> RecommendationRunData:
        return await self._runs.approve_cover_letter(
            user_id=self._user_id, run_id=run_id
        )

    async def list_conversations(self, limit: int = 30) -> list[ConversationSummary]:
        return await self._runs.list_conversations(user_id=self._user_id, limit=limit)

    async def get_conversation(self, thread_id: UUID) -> ConversationData:
        return await self._runs.get_conversation(
            user_id=self._user_id, thread_id=thread_id
        )

    async def delete_conversation(self, thread_id: UUID) -> None:
        await self._runs.delete_conversation(user_id=self._user_id, thread_id=thread_id)

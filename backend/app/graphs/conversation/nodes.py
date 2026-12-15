import asyncio
import hashlib
import json
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

from langchain_core.messages import AIMessage
from langgraph.types import interrupt

from app.agents.job_matching_agent import JobMatchReviewer, MatchReviewDecision
from app.agents.job_search_agent import JobSearchAgent
from app.agents.supervisor_agent import SupervisorAgent, SupervisorView
from app.core.exceptions import AppException, ResourceNotFoundException
from app.graphs.conversation.planning import (
    collect_missing_initial_inputs,
    plan_workflow,
)
from app.graphs.conversation.routing import route_after_intent
from app.graphs.conversation.state import ConversationState
from app.graphs.conversation.workflow import advance_workflow
from app.memory.history import (
    build_contextual_user_message,
    format_conversation_history,
)
from app.repositories.cv import CVRepository
from app.schemas.agent_protocol import (
    AgentMessage,
    AgentName,
    MessageKind,
    ReportStatus,
    SupervisorTarget,
)
from app.schemas.career_advice import CareerAdviceInput, CareerAdviceResult
from app.schemas.conversation import (
    ConversationRoute,
    ConversationStatus,
    RequiredInput,
)
from app.schemas.conversation_search_context import (
    ConversationSearchContext,
    apply_search_context_patch,
    split_search_locations,
)
from app.schemas.conversations_intent import IntentAnalysisInput
from app.schemas.cover_letter import CoverLetterInput, CoverLetterResult
from app.schemas.cv_analysis import CVAnalysisInput, CVAnalysisResult, CVQualityLevel
from app.schemas.human_review import (
    HumanReviewAction,
    HumanReviewDecision,
    HumanReviewRequest,
)
from app.schemas.job_matching import (
    JobMatchingInput,
    JobMatchingResult,
    JobMatchTarget,
    MatchRecommendation,
)
from app.schemas.job_search import JobSearchFilters, JobSearchRequest, JobSearchResult
from app.schemas.job_search_agent import JobSearchAgentTrace
from app.schemas.workflow import (
    MatchingExecutionSummary,
    WorkflowExecutionStatus,
    WorkflowJobMatch,
    WorkflowJobMatchOutcome,
    WorkflowJobMatchStatus,
    WorkflowStep,
)
from app.services.career_advice import CareerAdviceService
from app.services.conversation.intent_analyzer import ConversationIntentAnalyzer
from app.services.cover_letter import CoverLetterService
from app.services.cv_analysis import CVAnalysisService
from app.services.job_matching import JobMatchingService
from app.services.job_search import HybridJobSearchService
from app.services.job_search_context import build_job_search_context
from app.utils.agent_messages import (
    Outbox,
    latest_task_for,
    load_messages,
    message_by_seq,
    runs_by_agent,
)
from app.utils.serialization import to_json_compatible

logger = logging.getLogger(__name__)


MATCH_RECOMMENDATION_LABELS: dict[MatchRecommendation, str] = {
    MatchRecommendation.STRONG_MATCH: "rất phù hợp",
    MatchRecommendation.GOOD_MATCH: "phù hợp",
    MatchRecommendation.PARTIAL_MATCH: "phù hợp một phần",
    MatchRecommendation.LOW_MATCH: "mức độ phù hợp thấp",
}

CV_QUALITY_LABELS: dict[CVQualityLevel, str] = {
    CVQualityLevel.EXCELLENT: "rất tốt",
    CVQualityLevel.GOOD: "tốt",
    CVQualityLevel.NEEDS_IMPROVEMENT: "cần cải thiện",
    CVQualityLevel.WEAK: "còn yếu",
}

WORKFLOW_MATCH_LIMIT = 5

STEP_TO_AGENT: dict[WorkflowStep, AgentName] = {
    WorkflowStep.CV_ANALYSIS: AgentName.CV_ANALYSIS,
    WorkflowStep.JOB_SEARCH: AgentName.JOB_SEARCH,
    WorkflowStep.JOB_MATCHING: AgentName.JOB_MATCHING,
    WorkflowStep.CAREER_ADVICE: AgentName.CAREER_ADVICE,
    WorkflowStep.COVER_LETTER: AgentName.COVER_LETTER,
}
AGENT_TO_STEP: dict[AgentName, WorkflowStep] = {
    agent: step for step, agent in STEP_TO_AGENT.items()
}

# Cover letter warnings the writer can fix by rewriting (the signature is
# already corrected by the grounding check itself).
REVISABLE_LETTER_WARNINGS = ("Claim not found", "The letter mentions")

NodeFunction = Callable[[ConversationState], Awaitable[dict[str, Any]]]


class ConversationNodes:
    def __init__(
        self,
        *,
        analyzer: ConversationIntentAnalyzer,
        cv_repository: CVRepository,
        cv_analysis_service: CVAnalysisService,
        career_advice_service: CareerAdviceService,
        cover_letter_service: CoverLetterService,
        job_search_service: HybridJobSearchService,
        job_matching_service: JobMatchingService,
        workflow_matching_timeout_seconds: float = 180.0,
        job_search_agent: JobSearchAgent | None = None,
        supervisor: SupervisorAgent | None = None,
        match_reviewer: JobMatchReviewer | None = None,
        feedback_enabled: bool = True,
        low_fit_threshold: float = 60.0,
        max_feedback_rounds: int = 1,
        cover_letter_revision_enabled: bool = True,
    ) -> None:
        self._analyzer = analyzer
        self._cv_repository = cv_repository
        self._cv_analysis_service = cv_analysis_service
        self._career_advice_service = career_advice_service
        self._cover_letter_service = cover_letter_service
        self._job_search_service = job_search_service
        self._job_matching_service = job_matching_service
        self._workflow_matching_timeout_seconds = workflow_matching_timeout_seconds
        # When set, workflow job search runs as an agentic loop that may
        # re-search; otherwise it is a single deterministic search.
        self._job_search_agent = job_search_agent
        # Multi-agent coordination. Without an LLM the Supervisor follows its
        # deterministic policy; without a reviewer the Job Matching Agent
        # accepts its results instead of asking for a new search.
        self._supervisor = supervisor or SupervisorAgent(
            max_feedback_rounds=max_feedback_rounds
        )
        self._match_reviewer = match_reviewer
        self._feedback_enabled = feedback_enabled
        self._low_fit_threshold = low_fit_threshold
        self._max_feedback_rounds = max_feedback_rounds
        self._cover_letter_revision_enabled = cover_letter_revision_enabled

    async def resolve_context(self, state: ConversationState) -> dict[str, Any]:
        cv_id = state.get("cv_id")
        job_description = state.get("job_description")

        cv_profile = None

        if cv_id is not None:
            cv_profile = await self._cv_repository.get(cv_id)

            if cv_profile is None:
                raise ResourceNotFoundException(
                    resource="CV",
                    identifier=cv_id,
                )

        has_cv = cv_profile is not None
        # Jobs remembered from an earlier search are a usable job target too
        # ("so khớp với công việc vừa tìm", BUG-005).
        has_jd = bool(job_description) or bool(state.get("recent_jobs"))

        logger.info(
            "Conversation context resolved",
            extra={
                "cv_id": cv_id,
                "has_cv": has_cv,
                "has_jd": has_jd,
                "recent_job_count": len(state.get("recent_jobs") or []),
            },
        )

        return {
            "cv_profile": cv_profile,
            "has_cv": has_cv,
            "has_jd": has_jd,
        }

    async def analyze_intent(self, state: ConversationState) -> dict[str, Any]:
        analyzer_input = IntentAnalysisInput(
            message=state["message"],
            conversation_history=state.get(
                "conversation_history", "No previous conversation."
            ),
            has_cv=state.get("has_cv", False),
            has_jd=state.get("has_jd", False),
            search_context=state.get("search_context", ConversationSearchContext()),
        )

        intent = await self._analyzer.analyze(analyzer_input)

        logger.info(
            "Conversation intent analyzed",
            extra={
                "primary_intent": intent.primary_intent.value,
                "confidence": intent.confidence,
                "needs_clarification": intent.needs_clarification,
            },
        )

        return {"intent": intent}

    async def execute_cv_analysis(self, state: ConversationState) -> dict[str, Any]:
        cv_profile = state.get("cv_profile")

        if cv_profile is None:
            missing_inputs = [RequiredInput.CV]

            return {
                "route": ConversationRoute.CLARIFICATION,
                "status": ConversationStatus.NEEDS_CLARIFICATION,
                "missing_inputs": missing_inputs,
                "assistant_message": self._build_clarification_message(
                    missing_inputs=missing_inputs, generated_question=None
                ),
            }

        analysis_input = CVAnalysisInput(
            cv_profile=cv_profile,
            user_request=self._get_contextual_message(state),
        )

        result = await self._cv_analysis_service.analyze(analysis_input)

        assistant_message = self._build_cv_analysis_message(result)

        logger.info(
            "Conversation CV analysis completed",
            extra={
                "cv_id": state.get("cv_id"),
                "overall_score": result.overall_score,
                "quality_level": result.quality_level.value,
                "confidence": result.confidence,
            },
        )

        return {
            "route": ConversationRoute.CV_ANALYSIS,
            "status": ConversationStatus.COMPLETED,
            "missing_inputs": [],
            "assistant_message": assistant_message,
            "cv_analysis_result": result,
        }

    async def execute_career_advice(self, state: ConversationState) -> dict[str, Any]:
        # Ground "what should I learn for this job?" on the gaps found by the
        # previous match of the same CV (BUG-006).
        advice_input = CareerAdviceInput(
            user_request=self._get_contextual_message(state),
            cv_profile=state.get("cv_profile"),
            matching_results=self._previous_matching_results(state),
        )

        result = await self._career_advice_service.advise(advice_input)
        assistant_message = self._build_career_advice_message(result)

        logger.info(
            "Conversation career advice completed",
            extra={
                "cv_id": state.get("cv_id"),
                "is_personalized": result.is_personalized,
                "recommended_role_count": len(result.recommended_roles),
                "confidence": result.confidence,
            },
        )

        return {
            "route": ConversationRoute.CAREER_ADVICE,
            "status": ConversationStatus.COMPLETED,
            "missing_inputs": [],
            "assistant_message": assistant_message,
            "career_advice_result": result,
        }

    async def execute_cover_letter(self, state: ConversationState) -> dict[str, Any]:
        cv_profile = state.get("cv_profile")
        job_description = state.get("job_description")
        selected_job = state.get("cover_letter_job")
        missing_inputs: list[RequiredInput] = []

        if cv_profile is None:
            missing_inputs.append(RequiredInput.CV)

        # The job confirmed at the human review (possibly a remembered search
        # result) is a valid target even without a pasted JD.
        if selected_job is None and not job_description:
            missing_inputs.append(RequiredInput.JOB_DESCRIPTION)

        if missing_inputs:
            return {
                "route": ConversationRoute.CLARIFICATION,
                "status": ConversationStatus.NEEDS_CLARIFICATION,
                "missing_inputs": missing_inputs,
                "assistant_message": (
                    self._build_clarification_message(
                        missing_inputs=missing_inputs,
                        generated_question=None,
                    )
                ),
            }

        job = (
            JobMatchTarget.model_validate(selected_job)
            if selected_job is not None
            else JobMatchTarget(description=job_description)
        )
        letter_input = CoverLetterInput(
            user_request=self._cover_letter_request(state),
            cv_profile=cv_profile,
            job=job,
        )

        outbox = Outbox(state)
        result = await self._generate_cover_letter(letter_input, outbox)

        logger.info(
            "Conversation cover letter completed",
            extra={
                "cv_id": state.get("cv_id"),
                "language": result.language.value,
                "word_count": result.word_count,
                "confidence": result.confidence,
            },
        )

        return {
            "route": ConversationRoute.COVER_LETTER,
            "status": ConversationStatus.COMPLETED,
            "missing_inputs": [],
            "assistant_message": self._build_cover_letter_message(result),
            "cover_letter_result": result,
            **outbox.update(),
        }

    async def execute_job_matching(self, state: ConversationState) -> dict[str, Any]:
        cv_profile = state.get("cv_profile")
        job_description = self._direct_job_description(state)
        recent_jobs = [] if job_description else list(state.get("recent_jobs") or [])
        missing_inputs: list[RequiredInput] = []

        if cv_profile is None:
            missing_inputs.append(RequiredInput.CV)

        if not job_description and not recent_jobs:
            missing_inputs.append(RequiredInput.JOB_DESCRIPTION)

        if missing_inputs:
            return {
                "route": ConversationRoute.CLARIFICATION,
                "status": ConversationStatus.NEEDS_CLARIFICATION,
                "missing_inputs": missing_inputs,
                "assistant_message": self._build_clarification_message(
                    missing_inputs=missing_inputs, generated_question=None
                ),
            }

        if not job_description:
            # "So khớp CV của tôi với công việc vừa tìm": match the jobs
            # remembered from the previous search (BUG-005).
            return await self._match_recent_jobs(state, cv_profile, recent_jobs)

        matching_input = JobMatchingInput(
            cv_profile=cv_profile, job=JobMatchTarget(description=job_description)
        )

        result = await self._job_matching_service.match(matching_input)

        assistant_message = self._build_job_matching_message(result)

        logger.info(
            "Conversation job matching completed",
            extra={
                "cv_id": state.get("cv_id"),
                "job_id": result.job_id,
                "overall_score": result.overall_score,
                "recommendation": result.recommendation.value,
            },
        )

        return {
            "route": ConversationRoute.JOB_MATCHING,
            "status": ConversationStatus.COMPLETED,
            "missing_inputs": [],
            "assistant_message": assistant_message,
            "job_matching_result": result,
            **self._remember_matches(state, [result]),
        }

    async def _match_recent_jobs(
        self,
        state: ConversationState,
        cv_profile: Any,
        recent_jobs: list[Any],
    ) -> dict[str, Any]:
        ranked_matches, outcomes, execution = await self._match_jobs(
            cv_profile=cv_profile, jobs=recent_jobs
        )
        best = ranked_matches[0].match if ranked_matches else None

        if ranked_matches:
            assistant_message = self._build_workflow_matches_message(
                ranked_matches,
                heading="Tôi đã đánh giá CV của bạn với các công việc vừa tìm:",
            )
        else:
            assistant_message = (
                "Tôi chưa thể đánh giá mức độ phù hợp với các công việc vừa tìm. "
                "Bạn có thể thử lại hoặc dán mô tả công việc (JD) cụ thể."
            )

        return {
            "route": ConversationRoute.JOB_MATCHING,
            "status": self._status_for_execution(execution),
            "missing_inputs": [],
            "assistant_message": assistant_message,
            "job_matching_result": best,
            "workflow_job_matches": ranked_matches,
            "workflow_job_match_outcomes": outcomes,
            "matching_execution": execution,
            **self._remember_matches(
                state, [item.match for item in ranked_matches[:3]]
            ),
        }

    async def respond_clarification(self, state: ConversationState) -> dict[str, Any]:
        intent = state["intent"]
        missing_inputs = state.get("missing_inputs", [])

        assistant_message = self._build_clarification_message(
            missing_inputs=missing_inputs,
            generated_question=intent.clarification_question,
        )

        return {
            "route": ConversationRoute.CLARIFICATION,
            "status": ConversationStatus.NEEDS_CLARIFICATION,
            "missing_inputs": missing_inputs,
            "assistant_message": assistant_message,
        }

    async def respond_small_talk(
        self,
        state: ConversationState,
    ) -> dict[str, Any]:
        return {
            "route": ConversationRoute.SMALL_TALK,
            "status": ConversationStatus.COMPLETED,
            "missing_inputs": [],
            "assistant_message": (
                "Xin chào! Tôi có thể hỗ trợ bạn phân tích CV, "
                "tìm kiếm công việc, đánh giá mức độ phù hợp với JD "
                "và tư vấn định hướng nghề nghiệp."
            ),
        }

    async def respond_out_out_scope(self, state: ConversationState) -> dict[str, Any]:
        return {
            "route": ConversationRoute.OUT_OF_SCOPE,
            "status": ConversationStatus.COMPLETED,
            "missing_inputs": [],
            "assistant_message": (
                "Yêu cầu này nằm ngoài phạm vi hỗ trợ của hệ thống. "
                "Tôi có thể giúp bạn về CV, việc làm, JD và "
                "định hướng nghề nghiệp."
            ),
        }

    async def respond_general_question(
        self, state: ConversationState
    ) -> dict[str, Any]:
        advice_input = CareerAdviceInput(
            user_request=self._get_contextual_message(state),
            cv_profile=state.get("cv_profile"),
        )

        result = await self._career_advice_service.advise(advice_input)

        assistant_message = self._build_career_advice_message(result)

        return {
            "route": ConversationRoute.GENERAL_QUESTION,
            "status": ConversationStatus.COMPLETED,
            "missing_inputs": [],
            "assistant_message": assistant_message,
            "career_advice_result": result,
        }

    async def create_workflow(self, state: ConversationState) -> dict[str, Any]:
        workflow = plan_workflow(state)
        search_context = apply_search_context_patch(
            state.get("search_context"),
            state["intent"].search_context_patch,
        )
        missing_inputs = collect_missing_initial_inputs(
            workflow,
            has_cv=state.get("has_cv", False),
            has_jd=state.get("has_jd", False),
        )
        contextual_message = build_contextual_user_message(
            current_message=state["message"],
            search_context=search_context,
        )

        logger.info(
            "Conversation workflow planned",
            extra={
                "workflow_type": workflow.workflow_type.value,
                "steps": [step.value for step in workflow.steps],
                "current_step": (
                    workflow.current_step.value if workflow.current_step else None
                ),
            },
        )

        outbox = Outbox(state)
        planned = [STEP_TO_AGENT[step].value for step in workflow.steps]
        if planned and not missing_inputs:
            outbox.post(
                sender=AgentName.USER,
                receiver=AgentName.SUPERVISOR,
                kind=MessageKind.TASK,
                content=state["message"][:2_000],
                data={
                    "intent": state["intent"].primary_intent.value,
                    "workflow_type": workflow.workflow_type.value,
                    "initial_plan": planned,
                },
            )

        return {
            "workflow": workflow,
            "route": route_after_intent(state),
            "missing_inputs": missing_inputs,
            "search_context": search_context,
            "contextual_message": contextual_message,
            **outbox.update(),
        }

    async def execute_workflow_job_matching(
        self, state: ConversationState
    ) -> dict[str, Any]:
        workflow = state.get("workflow")
        cv_profile = state.get("cv_profile")
        search_result = state.get("job_search_result")

        if workflow is None:
            raise ValueError("Workflow plan is required for workflow job matching.")

        if cv_profile is None:
            raise ValueError("CV profile is required for workflow job matching.")

        if search_result is None:
            job_description = self._direct_job_description(state)
            recent_jobs = list(state.get("recent_jobs") or [])

            if job_description:
                matching_input = JobMatchingInput(
                    cv_profile=cv_profile,
                    job=JobMatchTarget(description=job_description),
                )

                result = await self._job_matching_service.match(matching_input)

                updated_workflow = advance_workflow(
                    workflow, WorkflowStep.JOB_MATCHING
                )

                return {
                    "job_matching_result": result,
                    "workflow": updated_workflow,
                    **self._remember_matches(state, [result]),
                }

            if not recent_jobs:
                raise ValueError(
                    "A job search result or job description is required "
                    "for workflow matching."
                )
            jobs = recent_jobs
        else:
            jobs = [hit.job for hit in search_result.items[:WORKFLOW_MATCH_LIMIT]]

        outbox = Outbox(state)
        # A second round answers the Job Search Agent's new results: keep the
        # jobs evaluated in the first round and rank everything together.
        rerun = self._handoff_request(state, outbox.messages, MessageKind.RESULT)

        ranked_matches, outcomes, matching_execution = await self._match_jobs(
            cv_profile=cv_profile, jobs=jobs
        )

        if rerun is not None:
            ranked_matches, outcomes, matching_execution = self._merge_rounds(
                state, ranked_matches, outcomes, matching_execution
            )

        if search_result is not None:
            await self._review_matches(
                state,
                outbox,
                cv_profile=cv_profile,
                search_query=search_result.query,
                ranked_matches=ranked_matches,
                outcomes=outcomes,
                execution=matching_execution,
            )

        updated_workflow = advance_workflow(
            workflow,
            WorkflowStep.JOB_MATCHING,
        )

        logger.info(
            "Workflow job matching completed",
            extra={
                "candidate_count": matching_execution.total,
                "matched_count": len(ranked_matches),
                "failed_count": matching_execution.failed,
                "skipped_count": matching_execution.skipped,
                "best_score": (
                    ranked_matches[0].match.overall_score if ranked_matches else None
                ),
                "next_step": updated_workflow.current_step.value,
            },
        )

        return {
            **outbox.update(),
            "workflow_job_matches": ranked_matches[:WORKFLOW_MATCH_LIMIT],
            "workflow_job_match_outcomes": outcomes,
            "matching_execution": matching_execution,
            "workflow": updated_workflow,
            **(
                {
                    "recent_jobs": [
                        item.job for item in ranked_matches[:WORKFLOW_MATCH_LIMIT]
                    ]
                }
                if rerun is not None and ranked_matches
                else {}
            ),
            **(
                self._remember_matches(
                    state, [item.match for item in ranked_matches[:3]]
                )
                if ranked_matches
                else {}
            ),
        }

    async def _match_jobs(
        self, *, cv_profile: Any, jobs: list[Any]
    ) -> tuple[
        list[WorkflowJobMatch], list[WorkflowJobMatchOutcome], MatchingExecutionSummary
    ]:
        """Match up to WORKFLOW_MATCH_LIMIT jobs concurrently under one timeout."""
        candidates = jobs[:WORKFLOW_MATCH_LIMIT]

        if not candidates:
            # No job to evaluate is not a failure (BUG-017).
            return [], [], MatchingExecutionSummary(
                status=WorkflowExecutionStatus.NO_RESULTS,
                total=0,
                succeeded=0,
                failed=0,
                skipped=0,
            )

        tasks = {
            asyncio.create_task(
                self._match_workflow_job(cv_profile=cv_profile, job=job)
            ): job
            for job in candidates
        }
        done, pending = await asyncio.wait(
            tasks,
            timeout=self._workflow_matching_timeout_seconds,
        )
        matches: list[WorkflowJobMatch] = []
        outcomes: list[WorkflowJobMatchOutcome] = []

        for task in done:
            job = tasks[task]
            try:
                result = task.result()
                matches.append(result)
                outcomes.append(
                    WorkflowJobMatchOutcome(
                        job=job,
                        status=WorkflowJobMatchStatus.SUCCESS,
                        match=result.match,
                    )
                )
            except Exception as exc:
                outcomes.append(
                    WorkflowJobMatchOutcome(
                        job=job,
                        status=WorkflowJobMatchStatus.FAILED,
                        error_code=getattr(exc, "code", type(exc).__name__)[:100],
                    )
                )
                logger.warning(
                    "A workflow job could not be matched",
                    extra={"error_type": type(exc).__name__},
                )

        for task in pending:
            task.cancel()
            outcomes.append(
                WorkflowJobMatchOutcome(
                    job=tasks[task],
                    status=WorkflowJobMatchStatus.SKIPPED,
                    error_code="WORKFLOW_MATCHING_TIMEOUT",
                )
            )

        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        ranked_matches = sorted(
            matches, key=lambda item: item.match.overall_score, reverse=True
        )
        succeeded = len(ranked_matches)
        failed = sum(item.status == WorkflowJobMatchStatus.FAILED for item in outcomes)
        skipped = sum(
            item.status == WorkflowJobMatchStatus.SKIPPED for item in outcomes
        )
        if succeeded == len(candidates):
            execution_status = WorkflowExecutionStatus.SUCCESS
        elif succeeded:
            execution_status = WorkflowExecutionStatus.PARTIAL_SUCCESS
        else:
            execution_status = WorkflowExecutionStatus.FAILED
        matching_execution = MatchingExecutionSummary(
            status=execution_status,
            total=len(candidates),
            succeeded=succeeded,
            failed=failed,
            skipped=skipped,
        )

        return ranked_matches, outcomes, matching_execution

    async def execute_workflow_job_search(
        self, state: ConversationState
    ) -> dict[str, Any]:
        workflow = state.get("workflow")

        if workflow is None:
            raise ValueError("Workflow plan is required for workflow job search.")

        request = self._build_job_search_request(state)

        search_context = build_job_search_context(state.get("cv_profile"))

        outbox = Outbox(state)
        feedback = self._handoff_request(state, outbox.messages, MessageKind.FEEDBACK)
        evaluated_ids: set[str] = set()
        if feedback is not None:
            # The Job Matching Agent asked for a new search: use its query,
            # keep the user's filters, and do not show it the same jobs again.
            query = str(feedback.data.get("query") or "").strip()
            if query:
                request = request.model_copy(update={"query": query[:500]})
            evaluated_ids = set(feedback.data.get("evaluated_job_ids") or [])

        trace: JobSearchAgentTrace | None = None

        if self._job_search_agent is not None:
            outcome = await self._job_search_agent.run(
                request,
                context=search_context,
                feedback=feedback.content if feedback is not None else None,
            )
            result = outcome.result
            trace = outcome.trace
        else:
            result = await self._job_search_service.search(
                request, context=search_context
            )

        if evaluated_ids:
            result = result.model_copy(
                update={
                    "items": [
                        hit
                        for hit in result.items
                        if hit.job.job_id not in evaluated_ids
                    ]
                }
            )

        if feedback is not None:
            new_ids = [hit.job.job_id for hit in result.items[:WORKFLOW_MATCH_LIMIT]]
            outbox.post(
                sender=AgentName.JOB_SEARCH,
                receiver=feedback.sender,
                kind=MessageKind.RESULT,
                content=(
                    f"Đã tìm lại theo phản hồi #{feedback.seq} với truy vấn "
                    f"'{request.query}': {len(new_ids)} việc mới chưa được đánh giá."
                ),
                status=ReportStatus.OK if new_ids else ReportStatus.NO_RESULTS,
                reply_to=feedback.seq,
                data={"query": request.query, "new_job_ids": new_ids},
            )

        updated_workflow = advance_workflow(
            workflow,
            WorkflowStep.JOB_SEARCH,
        )

        logger.info(
            "Workflow job search completed",
            extra={
                "query": request.query,
                "returned_items": len(result.items),
                "next_step": updated_workflow.current_step.value,
                "agent_attempts": len(trace.attempts) if trace else 1,
            },
        )

        return {
            **outbox.update(),
            "job_search_result": result,
            "job_search_trace": trace,
            "workflow": updated_workflow,
            # Remember what was just found for follow-up turns (BUG-005). An
            # empty search clears it: "the job just found" no longer exists.
            "recent_jobs": [hit.job for hit in result.items[:WORKFLOW_MATCH_LIMIT]],
        }

    async def execute_workflow_career_advice(
        self, state: ConversationState
    ) -> dict[str, Any]:
        workflow = state.get("workflow")

        if workflow is None:
            raise ValueError("Workflow plan is required for workflow career advice.")

        matching_results = [
            item.match for item in state.get("workflow_job_matches", [])[:3]
        ]

        direct_result = state.get("job_matching_result")

        if direct_result is not None and not matching_results:
            matching_results = [direct_result]

        if not matching_results:
            matching_results = self._previous_matching_results(state)

        notes = [
            message.content[:800]
            for message in load_messages(state.get("agent_messages"))
            if message.receiver == AgentName.CAREER_ADVICE
            and message.kind == MessageKind.INFORM
        ][:10]

        advice_input = CareerAdviceInput(
            user_request=self._get_contextual_message(state),
            cv_profile=state.get("cv_profile"),
            matching_results=matching_results,
            matching_execution=state.get("matching_execution"),
            agent_notes=notes,
        )

        result = await self._career_advice_service.advise(advice_input)

        updated_workflow = advance_workflow(
            workflow,
            WorkflowStep.CAREER_ADVICE,
        )

        logger.info(
            "Workflow career advice completed",
            extra={
                "is_personalized": result.is_personalized,
                "recommended_role_count": len(result.recommended_roles),
                "next_step": updated_workflow.current_step.value,
            },
        )

        return {
            "career_advice_result": result,
            "workflow": updated_workflow,
        }

    async def execute_workflow_cv_analysis(
        self, state: ConversationState
    ) -> dict[str, Any]:
        workflow = state.get("workflow")
        cv_profile = state.get("cv_profile")

        if workflow is None:
            raise ValueError("Workflow plan is required for workflow CV analysis.")

        if cv_profile is None:
            raise ValueError("CV profile is required for workflow CV analysis.")

        analysis_input = CVAnalysisInput(
            cv_profile=cv_profile,
            user_request=self._get_contextual_message(state),
        )

        result = await self._cv_analysis_service.analyze(analysis_input)

        outbox = Outbox(state)
        if WorkflowStep.CAREER_ADVICE in workflow.steps:
            weaknesses = [item.finding for item in result.weaknesses[:4]]
            improvements = [item.suggestion for item in result.improvements[:3]]
            if weaknesses or improvements:
                outbox.post(
                    sender=AgentName.CV_ANALYSIS,
                    receiver=AgentName.CAREER_ADVICE,
                    kind=MessageKind.INFORM,
                    content=(
                        f"Nhận xét CV (điểm {result.overall_score:.0f}/100). "
                        f"Điểm yếu: {'; '.join(weaknesses) or 'không có'}. "
                        f"Nên cải thiện: {'; '.join(improvements) or 'không có'}."
                    ),
                    data={"weaknesses": weaknesses, "improvements": improvements},
                )

        updated_workflow = advance_workflow(
            workflow,
            WorkflowStep.CV_ANALYSIS,
        )

        logger.info(
            "Workflow CV analysis completed",
            extra={
                "cv_id": state.get("cv_id"),
                "overall_score": result.overall_score,
                "quality_level": result.quality_level.value,
                "confidence": result.confidence,
                "next_step": updated_workflow.current_step.value,
            },
        )

        return {
            "cv_analysis_result": result,
            "workflow": updated_workflow,
            **outbox.update(),
        }

    async def execute_workflow_cover_letter(
        self, state: ConversationState
    ) -> dict[str, Any]:
        workflow = state.get("workflow")
        cv_profile = state.get("cv_profile")
        job_description = state.get("job_description")
        workflow_matches = state.get("workflow_job_matches", [])
        search_result = state.get("job_search_result")

        if workflow is None:
            raise ValueError("Workflow plan is required for workflow cover letter.")

        if cv_profile is None:
            raise ValueError("CV profile is required for workflow cover letter.")

        selected_job = state.get("cover_letter_job")
        if selected_job is not None:
            job = JobMatchTarget.model_validate(selected_job)
        elif workflow_matches:
            job = JobMatchTarget.from_normalized_job(workflow_matches[0].job)

        elif search_result is not None and search_result.items:
            job = JobMatchTarget.from_normalized_job(search_result.items[0].job)

        elif self._direct_job_description(state):
            job = JobMatchTarget(
                description=self._direct_job_description(state),
            )
        elif state.get("recent_jobs"):
            job = JobMatchTarget.from_normalized_job(state["recent_jobs"][0])
        elif job_description:
            job = JobMatchTarget(description=job_description)
        else:
            raise ValueError(
                "A matched job, job search result, or job description is "
                "required for workflow cover letter generation."
            )

        letter_input = CoverLetterInput(
            user_request=self._cover_letter_request(state),
            cv_profile=cv_profile,
            job=job,
        )

        outbox = Outbox(state)
        result = await self._generate_cover_letter(letter_input, outbox)

        updated_workflow = advance_workflow(
            workflow,
            WorkflowStep.COVER_LETTER,
        )

        logger.info(
            "Workflow cover letter completed",
            extra={
                "cv_id": state.get("cv_id"),
                "language": result.language.value,
                "word_count": result.word_count,
                "confidence": result.confidence,
                "next_step": updated_workflow.current_step.value,
            },
        )

        return {
            "cover_letter_result": result,
            "workflow": updated_workflow,
            **outbox.update(),
        }

    async def build_workflow_response(self, state: ConversationState) -> dict[str, Any]:
        cv_analysis = state.get("cv_analysis_result")
        search_result = state.get("job_search_result")
        matches = state.get("workflow_job_matches", [])
        matching_execution_value = state.get("matching_execution")
        matching_execution = (
            MatchingExecutionSummary.model_validate(matching_execution_value)
            if matching_execution_value is not None
            else None
        )
        career_advice = state.get("career_advice_result")
        cover_letter = state.get("cover_letter_result")
        direct_match = state.get("job_matching_result")

        response_sections: list[str] = []

        if cv_analysis is not None:
            response_sections.append(self._build_cv_analysis_message(cv_analysis))

        collaboration_note = self._build_collaboration_note(state)
        if collaboration_note and matches:
            response_sections.append(collaboration_note)

        refinement_note = self._build_search_refinement_note(
            state.get("job_search_trace")
        )
        if refinement_note and (matches or search_result is not None):
            response_sections.append(refinement_note)

        if matches:
            response_sections.append(
                self._build_workflow_matches_message(
                    matches,
                    heading=(
                        "Tôi đã tìm và đánh giá các công việc phù hợp nhất "
                        "với CV của bạn:"
                    ),
                )
            )

        elif direct_match is not None:
            # [CV_ANALYSIS, JOB_MATCHING] with a pasted JD (BUG-008).
            response_sections.append(self._build_job_matching_message(direct_match))

        elif search_result is not None:
            response_sections.append(
                self._build_job_search_message(
                    search_result,
                    used_cv=state.get("cv_profile") is not None,
                )
            )

        if career_advice is not None:
            response_sections.append(self._build_career_advice_message(career_advice))

        if cover_letter is not None:
            response_sections.append(self._build_cover_letter_message(cover_letter))

        if response_sections:
            assistant_message = "\n\n".join(response_sections)
        else:
            assistant_message = "Workflow đã hoàn thành nhưng chưa có kết quả phù hợp."

        logger.info(
            "Workflow response built",
            extra={
                "has_cv_analysis": cv_analysis is not None,
                "has_job_search": search_result is not None,
                "matched_jobs": len(matches),
                "has_career_advice": career_advice is not None,
                "has_cover_letter": cover_letter is not None,
            },
        )

        return {
            "route": route_after_intent(state),
            "status": self._status_for_execution(matching_execution),
            "missing_inputs": [],
            "assistant_message": assistant_message,
        }

    async def review_before_cover_letter(
        self, state: ConversationState
    ) -> dict[str, object]:
        candidates = self._cover_letter_candidates(state)
        if not candidates:
            # e.g. [JOB_SEARCH, COVER_LETTER] whose search found nothing: ask
            # for a JD instead of crashing the turn with a 500 (BUG-007).
            missing_inputs = [RequiredInput.JOB_DESCRIPTION]
            search_result = state.get("job_search_result")
            prefix = (
                "Tôi chưa tìm thấy công việc phù hợp với tiêu chí hiện tại. "
                if search_result is not None
                else ""
            )
            return {
                "route": ConversationRoute.CLARIFICATION,
                "status": ConversationStatus.NEEDS_CLARIFICATION,
                "missing_inputs": missing_inputs,
                "assistant_message": (
                    f"{prefix}Vui lòng cung cấp mô tả công việc (JD) hoặc mở "
                    "rộng tiêu chí tìm kiếm để tôi có thể viết Cover Letter."
                ),
                "human_review_request": None,
                "human_review_decision": None,
            }
        review_id = self._review_id("cover_letter_input", state, candidates)
        cv_profile = state.get("cv_profile")
        cv_version = self._content_version(
            cv_profile.model_dump(mode="json") if cv_profile is not None else None
        )
        review_request = HumanReviewRequest(
            review_id=review_id,
            review_type="cover_letter_confirmation",
            message=(
                "Hãy xác nhận CV, chọn công việc mục tiêu và chỉnh thông tin "
                "nếu cần trước khi tôi tạo bản nháp Cover Letter."
            ),
            data={
                "cv_id": state.get("cv_id"),
                "cv_name": state.get("cv_name"),
                "cv_version": cv_version,
                "jobs": candidates,
                "selected_job_id": candidates[0]["job_id"],
                "input_message": self._get_contextual_message(state),
            },
        )
        decision_payload = interrupt(review_request.model_dump(mode="json"))
        decision = HumanReviewDecision.model_validate(decision_payload)

        self._require_review_id(review_id, decision.review_id)
        outbox = Outbox(state)
        if decision.action == HumanReviewAction.REJECT:
            outbox.post(
                sender=AgentName.USER,
                receiver=AgentName.COVER_LETTER,
                kind=MessageKind.REJECTION,
                content=decision.feedback or "Người dùng không muốn tạo thư.",
            )
            return {
                "human_review_request": review_request,
                "human_review_decision": decision,
                **outbox.update(),
            }

        selected_id = decision.selected_job_id or candidates[0]["job_id"]
        candidate = next(
            (item for item in candidates if item["job_id"] == selected_id),
            None,
        )
        if candidate is None:
            raise AppException(
                status_code=409,
                code="INVALID_REVIEW_SELECTION",
                message="The selected job is not part of this review.",
            )
        overrides = decision.input_overrides
        selected_job = JobMatchTarget(
            job_id=(selected_id if len(selected_id) == 64 else None),
            title=overrides.get("job_title") or candidate.get("title"),
            company=overrides.get("company") or candidate.get("company"),
            description=(
                overrides.get("job_description") or candidate["description"]
            ),
            skills=candidate.get("skills", []),
        )

        outbox.post(
            sender=AgentName.USER,
            receiver=AgentName.COVER_LETTER,
            kind=MessageKind.APPROVAL,
            content=(
                f"Xác nhận viết thư cho: {selected_job.title or 'công việc đã chọn'}"
                + (f" tại {selected_job.company}" if selected_job.company else "")
                + "."
            ),
            data={"selected_job_id": selected_id},
        )

        return {
            "human_review_request": review_request,
            "human_review_decision": decision,
            "cover_letter_job": selected_job,
            "cover_letter_instructions": overrides.get("instructions"),
            **outbox.update(),
        }

    async def review_cover_letter_draft(
        self, state: ConversationState
    ) -> dict[str, Any]:
        raw_result = state.get("cover_letter_result")
        if raw_result is None:
            raise ValueError("Cover letter draft is required for review.")
        result = CoverLetterResult.model_validate(raw_result)
        review_id = self._review_id(
            "cover_letter_draft",
            state,
            result.model_dump(mode="json"),
        )
        review_request = HumanReviewRequest(
            review_id=review_id,
            review_type="cover_letter_draft",
            message="Vui lòng xem lại bản nháp Cover Letter trước khi xác nhận.",
            data={
                "draft": result.full_text,
                "word_count": result.word_count,
                "job": state.get("cover_letter_job"),
                "cv_id": state.get("cv_id"),
                "grounding_warnings": result.grounding_warnings,
            },
        )
        payload = interrupt(review_request.model_dump(mode="json"))
        decision = HumanReviewDecision.model_validate(payload)
        self._require_review_id(review_id, decision.review_id)

        if decision.action == HumanReviewAction.APPROVE and decision.edited_draft:
            edited = decision.edited_draft.strip()
            result = result.model_copy(
                update={
                    "full_text": edited,
                    "word_count": len(edited.split()),
                }
            )

        outbox = Outbox(state)
        approved = decision.action == HumanReviewAction.APPROVE
        outbox.post(
            sender=AgentName.USER,
            receiver=AgentName.COVER_LETTER,
            kind=MessageKind.APPROVAL if approved else MessageKind.REJECTION,
            content=(
                "Duyệt bản nháp (đã chỉnh sửa)."
                if approved and decision.edited_draft
                else "Duyệt bản nháp."
                if approved
                else decision.feedback or "Từ chối bản nháp."
            ),
        )

        return {
            "cover_letter_result": result,
            "cover_letter_draft_review": review_request,
            "cover_letter_draft_decision": decision,
            **outbox.update(),
        }

    async def respond_cover_letter_approved(
        self, state: ConversationState
    ) -> dict[str, Any]:
        raw_result = state.get("cover_letter_result")
        if raw_result is None:
            raise ValueError("Approved cover letter is required.")
        result = CoverLetterResult.model_validate(raw_result)
        return {
            "route": ConversationRoute.COVER_LETTER,
            "status": ConversationStatus.COMPLETED,
            "assistant_message": self._build_cover_letter_message(result),
        }

    async def respond_human_review_rejected(
        self, state: ConversationState
    ) -> dict[str, object]:
        decision = (
            state.get("cover_letter_draft_decision")
            or state.get("human_review_decision")
        )

        feedback = decision.feedback if decision else None

        message = "Đã dừng tạo Cover Letter theo yêu cầu của bạn."

        if feedback:
            message = f"{message} Phản hồi của bạn: {feedback}"

        return {
            "assistant_message": message,
            "status": ConversationStatus.COMPLETED,
        }

    @staticmethod
    def _require_review_id(expected: str, received: str) -> None:
        if expected != received:
            raise AppException(
                status_code=409,
                code="STALE_HUMAN_REVIEW",
                message="This review is no longer current.",
            )

    def _cover_letter_candidates(
        self, state: ConversationState
    ) -> list[dict[str, Any]]:
        matches = state.get("workflow_job_matches", [])
        if matches:
            return [
                {
                    **item.job.model_dump(mode="json"),
                    "match_score": item.match.overall_score,
                    "jd_version": self._content_version(
                        item.job.model_dump(mode="json")
                    ),
                }
                for item in matches[:5]
            ]
        search_result = state.get("job_search_result")
        if search_result is not None:
            jobs = [hit.job for hit in search_result.items[:5]]
            # A search ran in this turn: only its results (or a JD pasted in
            # this very request) are what the user means.
            description = (
                state.get("job_description")
                if state.get("job_description_provided")
                else None
            )
        else:
            description = self._direct_job_description(state)
            jobs = [] if description else list(state.get("recent_jobs") or [])[:5]

        if jobs:
            previous_scores = {
                result.job_id: result.overall_score
                for result in self._previous_matching_results(state)
                if result.job_id
            }
            return [
                {
                    **job.model_dump(mode="json"),
                    "match_score": previous_scores.get(job.job_id),
                    "jd_version": self._content_version(job.model_dump(mode="json")),
                }
                for job in jobs
            ]
        if description:
            return [
                {
                    "job_id": "direct_jd",
                    "title": None,
                    "company": None,
                    "description": description,
                    "skills": [],
                    "match_score": None,
                    "jd_version": self._content_version(description),
                }
            ]
        return []

    @staticmethod
    def _direct_job_description(state: ConversationState) -> str | None:
        """The JD to use, unless remembered search results are more recent.

        A JD sent in this request always wins. A JD kept from an earlier turn
        only wins when no job was found since then.
        """
        description = state.get("job_description")
        if not description:
            return None
        if state.get("job_description_provided") or not state.get("recent_jobs"):
            return description
        return None

    @staticmethod
    def _previous_matching_results(
        state: ConversationState,
    ) -> list[JobMatchingResult]:
        """Matches from earlier turns, only if they belong to the current CV."""
        results = state.get("last_matching_results") or []
        cv_id = state.get("cv_id")
        if not results or cv_id is None or state.get("last_matching_cv_id") != cv_id:
            return []
        return [JobMatchingResult.model_validate(item) for item in results[:3]]

    @staticmethod
    def _remember_matches(
        state: ConversationState, results: list[JobMatchingResult]
    ) -> dict[str, Any]:
        return {
            "last_matching_results": results[:3],
            "last_matching_cv_id": state.get("cv_id"),
        }

    @staticmethod
    def _status_for_execution(
        execution: MatchingExecutionSummary | None,
    ) -> ConversationStatus:
        if execution is None:
            return ConversationStatus.COMPLETED
        if execution.status == WorkflowExecutionStatus.PARTIAL_SUCCESS:
            return ConversationStatus.PARTIAL_SUCCESS
        if execution.status == WorkflowExecutionStatus.FAILED:
            return ConversationStatus.FAILED
        return ConversationStatus.COMPLETED

    @staticmethod
    def _build_workflow_matches_message(
        matches: list[WorkflowJobMatch], *, heading: str
    ) -> str:
        match_lines = [heading]
        for index, item in enumerate(matches, start=1):
            company = item.job.company or "Không rõ công ty"
            match_lines.append(
                f"{index}. {item.job.title} - {company}: "
                f"{item.match.overall_score:.1f}/100 "
                f"({MATCH_RECOMMENDATION_LABELS[item.match.recommendation]})"
            )
        return "\n".join(match_lines)

    @staticmethod
    def _content_version(value: Any) -> str:
        encoded = json.dumps(
            value, ensure_ascii=False, sort_keys=True, default=str
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()[:16]

    def _review_id(self, stage: str, state: ConversationState, value: Any) -> str:
        digest = self._content_version(
            {
                "stage": stage,
                "cv_id": state.get("cv_id"),
                "value": value,
            }
        )
        return f"review_{digest}"

    def _cover_letter_request(self, state: ConversationState) -> str:
        request = self._get_contextual_message(state)
        instructions = state.get("cover_letter_instructions")
        if instructions:
            return f"{request}\n\nUser-approved instructions: {instructions}"
        return request

    @staticmethod
    def _build_clarification_message(
        *, missing_inputs: list[RequiredInput], generated_question: str | None
    ) -> str:
        missing_cv = RequiredInput.CV in missing_inputs
        missing_jd = RequiredInput.JOB_DESCRIPTION in missing_inputs

        if missing_cv and missing_jd:
            return (
                "Vui lòng tải lên CV và cung cấp mô tả công việc "
                "để tôi thực hiện yêu cầu này."
            )

        if missing_cv:
            return "Vui lòng tải lên CV để tôi có thể thực hiện yêu cầu này."

        if missing_jd:
            return (
                "Vui lòng cung cấp mô tả công việc (JD) để tôi "
                "có thể thực hiện yêu cầu này."
            )

        if generated_question:
            return generated_question

        return "Bạn có thể cung cấp thêm thông tin về yêu cầu không?"

    @staticmethod
    def _build_search_refinement_note(
        trace: JobSearchAgentTrace | dict[str, Any] | None,
    ) -> str | None:
        """Tell the user when the agent replaced their search (transparency)."""
        if trace is None:
            return None

        trace = JobSearchAgentTrace.model_validate(trace)
        if not trace.refined:
            return None

        selected = trace.attempts[trace.selected_attempt - 1]
        note = (
            "Kết quả tìm kiếm ban đầu chưa sát yêu cầu nên tôi đã tự điều chỉnh "
            f'và tìm lại với truy vấn "{selected.query}".'
        )
        if trace.decision_reason:
            note += f" {trace.decision_reason}"
        return note

    @staticmethod
    def _build_job_search_message(result: JobSearchResult, *, used_cv: bool) -> str:
        returned_count = len(result.items)

        if returned_count == 0:
            return (
                "Tôi chưa tìm thấy công việc phù hợp với tiêu chí hiện tại. "
                "Bạn có thể thử mở rộng địa điểm, kỹ năng hoặc cấp độ kinh nghiệm."
            )

        if used_cv:
            return (
                f"Tôi đã chọn ra {returned_count} công việc có mức độ liên quan "
                "cao nhất dựa trên yêu cầu và thông tin nghề nghiệp trong CV của bạn."
            )

        return (
            f"Tôi đã chọn ra {returned_count} công việc có mức độ liên quan "
            "cao nhất với yêu cầu tìm kiếm của bạn."
        )

    @staticmethod
    def _build_job_matching_message(result: JobMatchingResult) -> str:
        recommendation_label = MATCH_RECOMMENDATION_LABELS[result.recommendation]

        return (
            f"Mức độ phù hợp của CV với công việc là "
            f"{result.overall_score:.2f}/100 "
            f"({recommendation_label}). {result.summary}"
        )

    @staticmethod
    def _build_cv_analysis_message(result: CVAnalysisResult) -> str:
        quality_label = CV_QUALITY_LABELS[result.quality_level]

        return (
            f"Điểm chất lượng nội dung CV của bạn là "
            f"{result.overall_score:.2f}/100 "
            f"(mức {quality_label}). {result.summary}"
        )

    @staticmethod
    def _build_career_advice_message(result: CareerAdviceResult) -> str:
        prefix = (
            "Dựa trên thông tin trong CV của bạn, "
            if result.is_personalized
            else "Dựa trên mục tiêu bạn cung cấp, "
        )

        if result.recommended_roles:
            primary_role = result.recommended_roles[0].role_title

            return f"{prefix}hướng ưu tiên là {primary_role}. {result.summary}"

        return f"{prefix}{result.summary}"

    @staticmethod
    def _build_cover_letter_message(result: CoverLetterResult) -> str:
        return (
            "Tôi đã tạo thư ứng tuyển dựa trên CV và "
            f"mô tả công việc của bạn "
            f"({result.word_count} từ)."
        )

    async def _match_workflow_job(self, *, cv_profile, job) -> WorkflowJobMatch:
        matching_input = JobMatchingInput(
            cv_profile=cv_profile,
            job=JobMatchTarget.from_normalized_job(job),
        )

        result = await self._job_matching_service.match(matching_input)

        return WorkflowJobMatch(job=job, match=result)

    # ------------------------------------------------------------------
    # Multi-agent coordination
    # ------------------------------------------------------------------
    async def supervise(self, state: ConversationState) -> dict[str, Any]:
        """Supervisor node: read the message log, hand off or finish."""
        workflow = state.get("workflow")
        outbox = Outbox(state)
        messages = outbox.messages
        planned = [
            STEP_TO_AGENT[step]
            for step in (workflow.steps if workflow is not None else [])
            if step in STEP_TO_AGENT
        ]
        runs = runs_by_agent(messages)
        handoffs = sum(
            1
            for message in messages
            if message.sender == AgentName.SUPERVISOR
            and message.kind == MessageKind.TASK
        )

        decision = await self._supervisor.decide(
            SupervisorView(
                user_request=self._get_contextual_message(state),
                planned=planned,
                completed=[agent for agent in planned if runs.get(agent)],
                messages=messages,
                handoffs=handoffs,
                runs=runs,
                feedback_enabled=self._feedback_enabled,
            )
        )
        handoff = decision.handoff
        data: dict[str, Any] = {
            "decided_by": handoff.source.value,
            "reason": handoff.reason,
        }
        if decision.declined_requests:
            data["declined_requests"] = list(decision.declined_requests)

        update: dict[str, Any] = {"handoff": handoff}
        if handoff.target == SupervisorTarget.FINISH:
            outbox.post(
                sender=AgentName.SUPERVISOR,
                receiver=AgentName.USER,
                kind=MessageKind.FINAL,
                content=handoff.reason,
                data=data,
            )
            if workflow is not None:
                update["workflow"] = workflow.model_copy(
                    update={"current_step": WorkflowStep.COMPLETED}
                )
        else:
            agent = AgentName(handoff.target.value)
            outbox.post(
                sender=AgentName.SUPERVISOR,
                receiver=agent,
                kind=MessageKind.TASK,
                content=handoff.task,
                reply_to=handoff.request_seq,
                data=data,
            )
            if workflow is not None:
                update["workflow"] = workflow.model_copy(
                    update={"current_step": AGENT_TO_STEP[agent]}
                )

        logger.info(
            "Supervisor decision",
            extra={
                "target": handoff.target.value,
                "decided_by": handoff.source.value,
                "llm_called": decision.llm_called,
                "handoffs": handoffs,
                "request_seq": handoff.request_seq,
            },
        )
        return {**update, **outbox.update()}

    def as_agent(self, agent: AgentName, node: NodeFunction) -> NodeFunction:
        """Wrap a worker node so it always reports back to the Supervisor.

        A node that already posted its own result (with a status it judged
        itself) is left as is; otherwise a result is summarized from the
        state update.
        """

        async def run(state: ConversationState) -> dict[str, Any]:
            before = len(state.get("agent_messages") or [])
            update = await node(state)
            outbox = Outbox(
                {
                    "agent_messages": update.get(
                        "agent_messages", state.get("agent_messages")
                    )
                }
            )
            reported = any(
                message.sender == agent
                and message.receiver == AgentName.SUPERVISOR
                and message.kind == MessageKind.RESULT
                for message in outbox.messages[before:]
            )
            if not reported:
                content, status, data = self._summarize_report(
                    agent, {**state, **update}
                )
                task = latest_task_for(outbox.messages, agent)
                outbox.post(
                    sender=agent,
                    receiver=AgentName.SUPERVISOR,
                    kind=MessageKind.RESULT,
                    content=content,
                    status=status,
                    reply_to=task.seq if task is not None else None,
                    data=data,
                )
            return {**update, **outbox.update()}

        run.__name__ = getattr(node, "__name__", agent.value)
        return run

    @staticmethod
    def _summarize_report(
        agent: AgentName, merged: dict[str, Any]
    ) -> tuple[str, ReportStatus, dict[str, Any]]:
        missing = merged.get("missing_inputs") or []
        if merged.get("status") == ConversationStatus.NEEDS_CLARIFICATION and missing:
            names = ", ".join(to_json_compatible(missing))
            return (
                f"Không thể thực hiện vì thiếu dữ liệu: {names}.",
                ReportStatus.NEEDS_INPUT,
                {"missing_inputs": to_json_compatible(missing)},
            )

        if agent == AgentName.CV_ANALYSIS and merged.get("cv_analysis_result"):
            result = CVAnalysisResult.model_validate(merged["cv_analysis_result"])
            return (
                f"Đã đánh giá CV: {result.overall_score:.0f}/100 "
                f"({CV_QUALITY_LABELS[result.quality_level]}), "
                f"{len(result.strengths)} điểm mạnh, {len(result.weaknesses)} "
                f"điểm yếu, {len(result.improvements)} gợi ý cải thiện.",
                ReportStatus.OK,
                {
                    "overall_score": result.overall_score,
                    "quality_level": result.quality_level.value,
                },
            )

        if agent == AgentName.JOB_SEARCH:
            result = merged.get("job_search_result")
            if result is None:
                return "Không có kết quả tìm kiếm.", ReportStatus.FAILED, {}
            result = JobSearchResult.model_validate(result)
            trace = merged.get("job_search_trace")
            attempts = (
                len(JobSearchAgentTrace.model_validate(trace).attempts) if trace else 1
            )
            titles = [hit.job.title for hit in result.items[:3]]
            data = {
                "query": result.query,
                "total": result.total,
                "returned": len(result.items),
                "search_attempts": attempts,
                "top_titles": titles,
            }
            if not result.items:
                return (
                    f"Không tìm thấy việc phù hợp sau {attempts} lần tìm.",
                    ReportStatus.NO_RESULTS,
                    data,
                )
            retry = (
                f" Agent đã tự tìm lại, tổng {attempts} lần." if attempts > 1 else ""
            )
            return (
                f"Tìm được {result.total} việc, trả về {len(result.items)}; "
                f"đứng đầu: {'; '.join(titles)}.{retry}",
                ReportStatus.OK,
                data,
            )

        if agent == AgentName.JOB_MATCHING:
            matches = merged.get("workflow_job_matches") or []
            direct = merged.get("job_matching_result")
            if matches:
                best = WorkflowJobMatch.model_validate(matches[0])
                return (
                    f"Đã so khớp {len(matches)} việc; cao nhất "
                    f"{best.match.overall_score:.0f}/100 ({best.job.title}).",
                    ReportStatus.OK,
                    {"best_score": best.match.overall_score, "evaluated": len(matches)},
                )
            if direct is not None:
                result = JobMatchingResult.model_validate(direct)
                return (
                    f"Đã so khớp CV với JD: {result.overall_score:.0f}/100.",
                    ReportStatus.OK,
                    {"best_score": result.overall_score},
                )
            return "Không có công việc nào được so khớp.", ReportStatus.NO_RESULTS, {}

        if agent == AgentName.CAREER_ADVICE and merged.get("career_advice_result"):
            result = CareerAdviceResult.model_validate(merged["career_advice_result"])
            roles = [role.role_title for role in result.recommended_roles[:3]]
            return (
                f"Đã tư vấn hướng '{result.career_goal}'; vai trò gợi ý: "
                f"{', '.join(roles) or 'không có'}; kỹ năng ưu tiên: "
                f"{', '.join(result.top_priority_skills) or 'không có'}.",
                ReportStatus.OK,
                {
                    "recommended_roles": roles,
                    "top_priority_skills": result.top_priority_skills,
                },
            )

        if agent == AgentName.COVER_LETTER and merged.get("cover_letter_result"):
            result = CoverLetterResult.model_validate(merged["cover_letter_result"])
            warnings = len(result.grounding_warnings)
            return (
                f"Đã viết thư {result.word_count} từ, {warnings} cảnh báo căn cứ "
                "CV; chờ người dùng duyệt.",
                ReportStatus.LOW_QUALITY if warnings else ReportStatus.OK,
                {"word_count": result.word_count, "warnings": warnings},
            )

        return "Đã hoàn thành nhiệm vụ.", ReportStatus.OK, {}

    @staticmethod
    def _handoff_request(
        state: ConversationState,
        messages: list[AgentMessage],
        kind: MessageKind,
    ) -> AgentMessage | None:
        """The peer message the Supervisor's current handoff acts on."""
        handoff = state.get("handoff")
        if handoff is None:
            return None
        request = message_by_seq(messages, handoff.request_seq)
        if request is None or request.kind != kind:
            return None
        return request

    @staticmethod
    def _merge_rounds(
        state: ConversationState,
        ranked_matches: list[WorkflowJobMatch],
        outcomes: list[WorkflowJobMatchOutcome],
        execution: MatchingExecutionSummary,
    ) -> tuple[
        list[WorkflowJobMatch], list[WorkflowJobMatchOutcome], MatchingExecutionSummary
    ]:
        previous_matches = [
            WorkflowJobMatch.model_validate(item)
            for item in state.get("workflow_job_matches") or []
        ]
        previous_outcomes = [
            WorkflowJobMatchOutcome.model_validate(item)
            for item in state.get("workflow_job_match_outcomes") or []
        ]
        seen = {item.job.job_id for item in ranked_matches}
        merged = ranked_matches + [
            item for item in previous_matches if item.job.job_id not in seen
        ]
        merged.sort(key=lambda item: item.match.overall_score, reverse=True)
        all_outcomes = previous_outcomes + outcomes

        def count(status: WorkflowJobMatchStatus) -> int:
            return sum(outcome.status == status for outcome in all_outcomes)

        succeeded = count(WorkflowJobMatchStatus.SUCCESS)
        failed = count(WorkflowJobMatchStatus.FAILED)
        skipped = count(WorkflowJobMatchStatus.SKIPPED)
        total = len(all_outcomes)
        if total == 0:
            status = WorkflowExecutionStatus.NO_RESULTS
        elif succeeded == total:
            status = WorkflowExecutionStatus.SUCCESS
        elif succeeded:
            status = WorkflowExecutionStatus.PARTIAL_SUCCESS
        else:
            status = WorkflowExecutionStatus.FAILED
        return (
            merged,
            all_outcomes,
            MatchingExecutionSummary(
                status=status,
                total=total,
                succeeded=succeeded,
                failed=failed,
                skipped=skipped,
            ),
        )

    async def _review_matches(
        self,
        state: ConversationState,
        outbox: Outbox,
        *,
        cv_profile: Any,
        search_query: str,
        ranked_matches: list[WorkflowJobMatch],
        outcomes: list[WorkflowJobMatchOutcome],
        execution: MatchingExecutionSummary,
    ) -> None:
        """The Job Matching Agent judges its own results.

        When the best fit is below the threshold and the Job Search Agent
        still has a feedback round left, the review LLM decides whether to
        send it feedback (``RequestNewJobSearch``) or to keep the results.
        The agent then reports to the Supervisor with the status it judged.
        """
        best = ranked_matches[0].match.overall_score if ranked_matches else None
        runs = runs_by_agent(outbox.messages)
        search_runs = runs.get(AgentName.JOB_SEARCH, 0)
        can_request = (
            self._feedback_enabled
            and search_runs <= self._max_feedback_rounds
            and execution.status != WorkflowExecutionStatus.FAILED
        )
        low_fit = best is None or best < self._low_fit_threshold
        decision: MatchReviewDecision | None = None

        if not low_fit:
            reason = (
                f"Điểm cao nhất {best:.0f} đạt ngưỡng {self._low_fit_threshold:.0f}: "
                "chấp nhận kết quả."
            )
            status = ReportStatus.OK
        elif not can_request:
            reason = (
                "Độ phù hợp thấp nhưng không còn lượt yêu cầu tìm lại: giữ kết quả."
                if self._feedback_enabled
                else "Độ phù hợp thấp; vòng phản hồi đang tắt: giữ kết quả."
            )
            status = (
                ReportStatus.NO_RESULTS if best is None else ReportStatus.LOW_QUALITY
            )
        else:
            if self._match_reviewer is not None:
                decision = await self._match_reviewer.review(
                    user_request=self._get_contextual_message(state),
                    search_query=search_query,
                    candidate=build_job_search_context(cv_profile),
                    matches=[(item.job, item.match) for item in ranked_matches],
                    best_score=best,
                    threshold=self._low_fit_threshold,
                )
            if decision is None:
                decision = MatchReviewDecision(
                    request_new_search=False,
                    reason="Không có bước đánh giá LLM: giữ kết quả hiện có.",
                )
            reason = decision.reason
            status = (
                ReportStatus.NO_RESULTS if best is None else ReportStatus.LOW_QUALITY
            )

            if decision.request_new_search and decision.query:
                evaluated = [o.job.job_id for o in outcomes]
                feedback = outbox.post(
                    sender=AgentName.JOB_MATCHING,
                    receiver=AgentName.JOB_SEARCH,
                    kind=MessageKind.FEEDBACK,
                    content=decision.reason,
                    status=status,
                    data={
                        "query": decision.query,
                        "best_score": best,
                        "threshold": self._low_fit_threshold,
                        "evaluated_job_ids": evaluated,
                        "decided_by": decision.source,
                    },
                )
                reason = (
                    f"Độ phù hợp thấp: đã gửi phản hồi #{feedback.seq} yêu cầu "
                    f"tìm lại với truy vấn '{decision.query}'."
                )

        workflow = state.get("workflow")
        requested = decision is not None and decision.request_new_search
        if (
            not requested
            and ranked_matches
            and workflow is not None
            and WorkflowStep.CAREER_ADVICE in workflow.steps
        ):
            gaps = Counter(
                gap
                for item in ranked_matches[:3]
                for gap in item.match.gaps[:5]
            )
            common = [gap for gap, _ in gaps.most_common(5)]
            if common:
                outbox.post(
                    sender=AgentName.JOB_MATCHING,
                    receiver=AgentName.CAREER_ADVICE,
                    kind=MessageKind.INFORM,
                    content=(
                        "Khoảng trống lặp lại trong các việc phù hợp nhất: "
                        + "; ".join(common)
                    ),
                    data={"common_gaps": common},
                )

        task = latest_task_for(outbox.messages, AgentName.JOB_MATCHING)
        best_title = ranked_matches[0].job.title if ranked_matches else None
        summary = (
            f"Đã so khớp {execution.succeeded}/{execution.total} việc; cao nhất "
            f"{best:.0f}/100 ({best_title}). "
            if best is not None
            else "Không có việc nào để so khớp. "
        )
        outbox.post(
            sender=AgentName.JOB_MATCHING,
            receiver=AgentName.SUPERVISOR,
            kind=MessageKind.RESULT,
            content=f"{summary}{reason}",
            status=status,
            reply_to=task.seq if task is not None else None,
            data={
                "best_score": best,
                "evaluated": execution.total,
                "succeeded": execution.succeeded,
                "threshold": self._low_fit_threshold,
                "requested_new_search": requested,
                "review_source": decision.source if decision else "rule",
            },
        )

    async def _generate_cover_letter(
        self, letter_input: CoverLetterInput, outbox: Outbox
    ) -> CoverLetterResult:
        """Write, check against the CV, and rewrite once if needed."""
        result = await self._cover_letter_service.generate(letter_input)
        issues = [
            warning
            for warning in result.grounding_warnings
            if warning.startswith(REVISABLE_LETTER_WARNINGS)
        ]
        if not (self._cover_letter_revision_enabled and issues):
            return result

        review = outbox.post(
            sender=AgentName.COVER_LETTER,
            receiver=AgentName.COVER_LETTER,
            kind=MessageKind.FEEDBACK,
            content=(
                "Tự kiểm tra bản nháp với CV phát hiện thông tin không có căn cứ: "
                + "; ".join(issues[:4])
                + ". Viết lại, chỉ dùng thông tin có trong CV."
            ),
            status=ReportStatus.LOW_QUALITY,
            data={"issues": issues[:10]},
        )
        note = (
            "Revision note: a previous draft made claims that the CV does not "
            "support: " + "; ".join(issues[:4]) + ". Rewrite the letter using "
            "only facts present in the CV."
        )
        revised_input = letter_input.model_copy(
            update={"user_request": f"{note}\n\n{letter_input.user_request}"[:2_000]}
        )
        try:
            revised = await self._cover_letter_service.generate(revised_input)
        except AppException:
            return result

        better = len(revised.grounding_warnings) < len(result.grounding_warnings)
        outbox.post(
            sender=AgentName.COVER_LETTER,
            receiver=AgentName.COVER_LETTER,
            kind=MessageKind.RESULT,
            content=(
                f"Bản viết lại còn {len(revised.grounding_warnings)} cảnh báo "
                f"(trước: {len(result.grounding_warnings)}): "
                + ("dùng bản viết lại." if better else "giữ bản đầu.")
            ),
            reply_to=review.seq,
            data={"kept": "revised" if better else "first"},
        )
        return revised if better else result

    def _build_collaboration_note(self, state: ConversationState) -> str | None:
        """Tell the user when agents changed the plan through feedback."""
        messages = load_messages(state.get("agent_messages"))
        feedback = next(
            (
                message
                for message in messages
                if message.kind == MessageKind.FEEDBACK
                and message.sender == AgentName.JOB_MATCHING
                and message.receiver == AgentName.JOB_SEARCH
            ),
            None,
        )
        if feedback is None:
            return None
        acted = any(
            message.sender == AgentName.SUPERVISOR
            and message.reply_to == feedback.seq
            for message in messages
        )
        if not acted:
            return None
        best = feedback.data.get("best_score")
        score = f" (cao nhất {best:.0f}/100)" if isinstance(best, (int, float)) else ""
        return (
            f"Các công việc tìm được ở lần đầu phù hợp thấp với CV{score}, nên "
            "agent so khớp đã yêu cầu agent tìm kiếm tìm lại với truy vấn "
            f"\"{feedback.data.get('query')}\". Kết quả dưới đây gộp cả hai lần tìm."
        )

    async def prepare_turn(self, state: ConversationState) -> dict[str, Any]:
        message = state["message"]
        messages = state.get("messages", [])

        conversation_history = format_conversation_history(
            messages,
            current_message=message,
        )

        contextual_message = build_contextual_user_message(
            current_message=message,
            search_context=state.get("search_context"),
        )

        logger.info(
            "Conversation turn prepared",
            extra={
                "history_message_count": len(messages),
                "has_previous_context": (
                    conversation_history != "No previous conversation."
                ),
            },
        )

        return {
            "conversation_history": conversation_history,
            "contextual_message": contextual_message,
            "workflow": None,
            "agent_messages": [],
            "handoff": None,
            "missing_inputs": [],
            "cv_profile": None,
            "has_cv": False,
            "has_jd": False,
            "human_review_request": None,
            "human_review_decision": None,
            "cover_letter_job": None,
            "cover_letter_instructions": None,
            "cover_letter_draft_review": None,
            "cover_letter_draft_decision": None,
            "cv_analysis_result": None,
            "career_advice_result": None,
            "cover_letter_result": None,
            "job_search_result": None,
            "job_search_trace": None,
            "job_matching_result": None,
            "workflow_job_matches": [],
            "workflow_job_match_outcomes": [],
            "matching_execution": None,
        }

    async def record_assistant_message(
        self, state: ConversationState
    ) -> dict[str, Any]:
        assistant_message = state.get("assistant_message")

        if not assistant_message:
            return {}

        return {
            "messages": [
                AIMessage(
                    content=assistant_message,
                    additional_kwargs={
                        "result": self._build_message_result(state),
                    },
                ),
            ],
            # The source profile is reloaded from the owned CV on the next
            # turn. Do not retain the full document in the terminal graph
            # state after a response has been produced.
            "cv_profile": None,
        }

    @staticmethod
    def _build_message_result(state: ConversationState) -> dict[str, Any]:
        result: dict[str, Any] = {
            "assistant_message": state.get("assistant_message"),
            "turn_id": state.get("turn_id"),
            "route": to_json_compatible(state.get("route")),
            "status": to_json_compatible(state.get("status")),
            "cv_id": state.get("cv_id"),
            "missing_inputs": to_json_compatible(state.get("missing_inputs", [])),
            "search_context": to_json_compatible(state.get("search_context", {})),
        }

        model_fields = (
            "intent",
            "workflow",
            "cv_analysis_result",
            "career_advice_result",
            "cover_letter_result",
            "job_search_result",
            "job_matching_result",
        )

        for field_name in model_fields:
            value = state.get(field_name)
            result[field_name] = to_json_compatible(value)

        result["workflow_job_matches"] = to_json_compatible(
            state.get("workflow_job_matches", [])
        )
        result["workflow_job_match_outcomes"] = to_json_compatible(
            state.get("workflow_job_match_outcomes", [])
        )
        result["matching_execution"] = to_json_compatible(
            state.get("matching_execution")
        )
        result["agent_messages"] = to_json_compatible(
            state.get("agent_messages", [])
        )

        return result

    @staticmethod
    def _get_contextual_message(state: ConversationState) -> str:
        return state.get("contextual_message") or state["message"]

    @classmethod
    def _build_job_search_request(cls, state: ConversationState) -> JobSearchRequest:
        context = ConversationSearchContext.model_validate(
            state.get("search_context") or {}
        )
        filters = JobSearchFilters(
            locations=split_search_locations(context.location),
            seniority_levels=[context.seniority] if context.seniority else [],
            work_modes=[context.work_mode] if context.work_mode else [],
        )

        return JobSearchRequest(
            query=cls._get_contextual_message(state),
            filters=filters,
            page=1,
            page_size=10,
        )

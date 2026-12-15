"""Nodes of the job assistant workflow: one node per agent.

Every node reads the shared state (the blackboard), runs its agent, posts the
agent's messages to the shared log and returns a state update. Workers answer
the message that set them to work (the Orchestrator's task or the Reviewer's
feedback) and report to the Orchestrator.

Agents also talk to each other while they work. A node hands its agent a
callback that runs another agent and posts the exchange to the log:

* Matching / Cover Letter Writer -> CV Agent: ``query`` / ``answer`` (does the
  CV show this requirement / support this claim?)
* Career Advisor -> Job Search: ``query`` / ``answer`` (how many open jobs ask
  for these skills?)
* Matching -> Job Search: ``feedback`` (search again, these jobs fit poorly),
  which the Orchestrator honours or declines.
* Reviewer -> CV Agent: ``query`` / ``answer`` (does the CV support a
  requirement a match counted as missing, or a detail of the letter?)
* Reviewer -> user: ``query`` when the results are weak and only the user
  can improve them; the question is added to the answer.
* User -> the agent that produced a disputed result: ``critique``, answered
  with an ``answer`` that accepts, partially accepts or rejects it.
"""

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Protocol

from app.agents.career_advisor_agent import CareerAdvisorAgent, CareerContext
from app.agents.cover_letter_writer_agent import CoverLetterWriterAgent, LetterContext
from app.agents.cv_agent import CVAgent, assess_completeness, describe_completeness
from app.agents.job_search_agent import JobSearchAgent, skill_demand
from app.agents.matching_agent import MatchingAgent, MatchingContext
from app.agents.orchestrator_agent import (
    OrchestratorAgent,
    RequestContext,
    plan_steps,
    request_key,
    runnable_goals,
)
from app.agents.reviewer_agent import (
    ReviewerAgent,
    ReviewerView,
    find_issues,
    rule_user_question,
)
from app.core.exceptions import AppException
from app.graphs.recommendation.state import RecommendationState
from app.schemas.agent_protocol import MessageKind, ReportStatus
from app.schemas.cv_profile import CVProfile
from app.schemas.job_search import JobSearchFilters, JobSearchRequest, JobSearchResult
from app.schemas.job_search_context import JobSearchContext
from app.schemas.recommendation import (
    CRITIQUE_OWNERS,
    PIPELINE_STEPS,
    USER_GOAL_LABELS,
    ApprovedLetter,
    CandidateProfile,
    CritiqueResponse,
    CritiqueVerdict,
    CVEvidenceAnswer,
    FinalRecommendation,
    FoundJob,
    JobPosting,
    MatchOutcomeStatus,
    ParsedJob,
    PipelineAgent,
    PipelineMessage,
    RecommendationStats,
    RequestAnalysis,
    ReviewTarget,
    SearchRound,
    MarketOutlook,
    SkillDemand,
    UserGoal,
    CritiqueAspect,
    downstream_of,
)
from app.services.job_search_context import build_job_search_context
from app.tools.answer_composer import AnswerComposer
from app.tools.candidate_profiler import CandidateProfiler
from app.tools.jd_parser import JDParser
from app.utils.pipeline_messages import PipelineOutbox, latest_message

logger = logging.getLogger(__name__)

AGENT_NAMES: dict[PipelineAgent, str] = {
    PipelineAgent.CV: "CV Agent",
    PipelineAgent.JOB_SEARCH: "Job Search",
    PipelineAgent.MATCHING: "Matching",
    PipelineAgent.CAREER_ADVISOR: "Career Advisor",
    PipelineAgent.COVER_LETTER_WRITER: "Cover Letter Writer",
    PipelineAgent.REVIEWER: "Reviewer",
}

# The work steps as the user reads them (an answer that stopped early).
STEP_LABELS: dict[PipelineAgent, str] = {
    PipelineAgent.CV: "đọc CV",
    PipelineAgent.JOB_SEARCH: "tìm việc",
    PipelineAgent.MATCHING: "so khớp CV với việc",
    PipelineAgent.CAREER_ADVISOR: "lập lộ trình nghề nghiệp",
    PipelineAgent.COVER_LETTER_WRITER: "viết thư ứng tuyển",
}

MISSING_INPUT_TEXT = {
    "cv": "CV",
    "job_description": "JD hoặc công việc cụ thể",
    "search_topic": "loại công việc muốn tìm",
    "previous_result": "kết quả trước để xem lại",
    "letter_rewrite": "xác nhận viết bản mới cho thư đã duyệt",
}

WORKERS = frozenset(
    {
        PipelineAgent.CV,
        PipelineAgent.JOB_SEARCH,
        PipelineAgent.MATCHING,
        PipelineAgent.CAREER_ADVISOR,
        PipelineAgent.COVER_LETTER_WRITER,
    }
)

AskCV = Callable[[str, list[str]], Awaitable[tuple[CVEvidenceAnswer, CVProfile]]]


class JobSearchExecutor(Protocol):
    async def search(
        self, request: JobSearchRequest, *, context: JobSearchContext | None = None
    ) -> JobSearchResult: ...


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------
def mark_done(
    completed: Sequence[PipelineAgent] | None, agent: PipelineAgent
) -> list[PipelineAgent]:
    """``agent`` is up to date; every step that depends on it is not."""
    stale = downstream_of(agent)
    done = (set(completed or []) - stale) | {agent}
    return [step for step in PIPELINE_STEPS if step in done]


def mark_stale(
    completed: Sequence[PipelineAgent] | None, agent: PipelineAgent
) -> list[PipelineAgent]:
    """``agent`` must redo its work, and so must every step after it."""
    stale = downstream_of(agent) | {agent}
    return [step for step in PIPELINE_STEPS if step in set(completed or []) - stale]


def resolve_target_jobs(
    analysis: RequestAnalysis,
    request: str,
    previous: Sequence[JobPosting],
    previous_result: FinalRecommendation | None = None,
) -> list[JobPosting]:
    """Jobs the request is about: a pasted job description, earlier jobs it
    names, or, for a critique, the jobs (or the letter's job) it disputes."""
    targets: list[JobPosting] = []
    if analysis.jd_in_message and request.strip():
        targets.append(JobPosting.from_text(request, title=analysis.target_role))
    for ref in analysis.job_refs:
        index = int(ref[1:]) - 1
        if 0 <= index < len(previous):
            targets.append(previous[index].model_copy(update={"origin": "previous"}))
    if UserGoal.CRITIQUE in analysis.goals and previous_result is not None:
        aspect = analysis.critique_aspect
        if aspect == CritiqueAspect.JOB_FIT and not analysis.job_refs:
            by_id = {job.job_id: job for job in previous}
            for item in previous_result.recommended_jobs[:3]:
                if item.job_id in by_id:
                    targets.append(
                        by_id[item.job_id].model_copy(update={"origin": "previous"})
                    )
        if (
            aspect == CritiqueAspect.COVER_LETTER
            and not targets
            and previous_result.cover_letter_job is not None
        ):
            targets.append(
                previous_result.cover_letter_job.model_copy(update={"origin": "previous"})
            )
    unique: dict[str, JobPosting] = {}
    for job in targets:
        unique.setdefault(job.job_id, job)
    return list(unique.values())


def approved_letter_for(
    targets: Sequence[JobPosting], letters: Sequence[ApprovedLetter]
) -> ApprovedLetter | None:
    """The latest letter the user approved for one of the target jobs."""
    ids = {job.job_id for job in targets}
    return next((item for item in reversed(letters) if item.job.job_id in ids), None)


def market_summary(
    parsed_jobs: Sequence[ParsedJob], role: str | None
) -> tuple[list[str], list[str]]:
    """What the found job posts ask for: notes for the Career Advisor and the
    most requested skills."""
    usable = [job for job in parsed_jobs if job.quality.is_sufficient] or list(
        parsed_jobs
    )
    if not usable:
        return [], []
    skills: Counter[str] = Counter()
    labels: dict[str, str] = {}
    for job in usable:
        for skill in job.job.skills:
            key = skill.casefold()
            skills[key] += 1
            labels.setdefault(key, skill)
    top = [labels[key] for key, _ in skills.most_common(10)]
    titles = ", ".join(dict.fromkeys(job.job.title for job in usable[:5]))
    notes = [
        f"Đã phân tích {len(usable)} tin tuyển dụng"
        + (f" cho vị trí {role}" if role else "")
        + f", ví dụ: {titles}."
    ]
    if top:
        notes.append("Kỹ năng được yêu cầu nhiều nhất: " + ", ".join(top) + ".")
    return notes, top


def work_order(
    messages: Sequence[PipelineMessage], agent: PipelineAgent
) -> tuple[PipelineMessage | None, PipelineMessage | None]:
    """The latest task or feedback that set ``agent`` to work, and the
    feedback it carries (a Reviewer's feedback, or another agent's request
    the Orchestrator passed on)."""
    order = latest_message(
        messages, receiver=agent, kinds=(MessageKind.TASK, MessageKind.FEEDBACK)
    )
    if order is None:
        return None, None
    if order.kind == MessageKind.FEEDBACK:
        return order, order
    seq = order.data.get("feedback_seq")
    if seq:
        return order, next((item for item in messages if item.seq == seq), None)
    return order, None


def open_critique(
    messages: Sequence[PipelineMessage], agent: PipelineAgent
) -> PipelineMessage | None:
    """The user's critique addressed to ``agent`` that it has not answered."""
    critique = latest_message(messages, receiver=agent, kinds=(MessageKind.CRITIQUE,))
    if critique is None:
        return None
    answered = any(
        item.kind == MessageKind.ANSWER and item.reply_to == critique.seq
        for item in messages
    )
    return None if answered else critique


def pending_requests(
    messages: Sequence[PipelineMessage], handled: Sequence[int]
) -> list[PipelineMessage]:
    """Requests between worker agents the Orchestrator has not handled."""
    done = set(handled)
    return [
        item
        for item in messages
        if item.kind == MessageKind.FEEDBACK
        and item.sender in WORKERS
        and item.receiver in WORKERS
        and item.seq not in done
    ]


def agent_exchanges(messages: Sequence[PipelineMessage]) -> list[str]:
    """The agents' questions, answers and requests, for the final answer."""
    by_seq = {item.seq: item for item in messages}
    lines: list[str] = []
    for item in messages:
        if (
            item.kind == MessageKind.ANSWER
            and item.receiver != PipelineAgent.USER
            and item.reply_to in by_seq
        ):
            question = by_seq[item.reply_to]
            lines.append(
                f"{question.sender.value} asked {question.receiver.value}: "
                f"{question.content[:160]} -> {item.content[:220]}"
            )
        elif item.kind == MessageKind.FEEDBACK:
            lines.append(
                f"{item.sender.value} asked {item.receiver.value} to redo its work: "
                f"{item.content[:220]}"
            )
        elif item.kind == MessageKind.INFORM and item.data.get("declined"):
            lines.append(f"orchestrator_agent declined a request: {item.content[:220]}")
    return lines[-10:]


def with_response(
    responses: Sequence[CritiqueResponse] | None, response: CritiqueResponse
) -> list[CritiqueResponse]:
    kept = [item for item in responses or [] if item.agent != response.agent]
    return [*kept, response]


def _ensure_cv_profile(state: RecommendationState) -> CVProfile:
    profile = state.get("cv_profile")
    if profile is None:
        raise ValueError("The CV Agent must run before this agent.")
    return profile


def _error_code(exc: Exception) -> str:
    code = exc.code if isinstance(exc, AppException) else type(exc).__name__
    return str(code)[:100]


# --------------------------------------------------------------------------
# Nodes
# --------------------------------------------------------------------------
class RecommendationNodes:
    def __init__(
        self,
        *,
        cv_agent: CVAgent,
        job_search_service: JobSearchExecutor,
        matching_agent: MatchingAgent,
        reviewer: ReviewerAgent,
        composer: AnswerComposer,
        orchestrator: OrchestratorAgent | None = None,
        job_search_agent: JobSearchAgent | None = None,
        career_advisor: CareerAdvisorAgent | None = None,
        cover_letter_writer: CoverLetterWriterAgent | None = None,
        jd_parser: JDParser | None = None,
        max_matches: int = 5,
        min_usable_jds: int = 3,
        max_revisions: int = 1,
        search_page_size: int = 10,
    ) -> None:
        self._cv_agent = cv_agent
        self._job_search_service = job_search_service
        self._matching_agent = matching_agent
        self._reviewer = reviewer
        self._composer = composer
        self._orchestrator = orchestrator or OrchestratorAgent()
        self._job_search_agent = job_search_agent
        self._career_advisor = career_advisor
        self._cover_letter_writer = cover_letter_writer
        self._jd_parser = jd_parser or JDParser()
        self._max_matches = max_matches
        self._min_usable_jds = min_usable_jds
        self._max_revisions = max_revisions
        self._search_page_size = search_page_size

    # ------------------------------------------------------------------
    # Orchestrator Agent
    # ------------------------------------------------------------------
    async def orchestrate(self, state: RecommendationState) -> dict[str, Any]:
        outbox = PipelineOutbox(state)
        update: dict[str, Any] = {}
        analysis = state.get("analysis")
        plan = list(state.get("plan") or [])

        if analysis is None:
            analysis, plan, targets = await self._plan(state, outbox)
            update.update(
                analysis=analysis,
                plan=plan,
                target_jobs=targets,
                found_jobs=[
                    FoundJob(job=job, search_round=0, search_rank=rank)
                    for rank, job in enumerate(targets, start=1)
                ],
            )
            completed: list[PipelineAgent] = []
        else:
            completed = list(state.get("completed_steps") or [])

        handled = list(state.get("handled_requests") or [])
        request_counts = dict(state.get("request_counts") or {})
        retry_counts = dict(state.get("retry_counts") or {})
        pending = pending_requests(outbox.messages, handled)
        last_report = latest_message(
            outbox.messages,
            receiver=PipelineAgent.ORCHESTRATOR,
            kinds=(MessageKind.RESULT,),
        )
        steps_taken = state.get("steps_taken", 0)

        decision = await self._orchestrator.decide(
            plan=plan,
            completed=completed,
            steps_taken=steps_taken,
            request=analysis.summary,
            pending=pending,
            last_report=last_report,
            retry_counts=retry_counts,
            request_counts=request_counts,
        )
        option = decision.option
        decision_data = {
            "reason": decision.reason,
            "source": decision.source.value,
            "options": [
                f"{item.kind}:{item.agent.value if item.agent else 'finish'}"
                for item in decision.options
            ],
        }

        # A request the Orchestrator does not pass on is declined, with why.
        for message in pending:
            handled.append(message.seq)
            if option.request is not None and option.request.seq == message.seq:
                continue
            outbox.post(
                sender=PipelineAgent.ORCHESTRATOR,
                receiver=message.sender,
                kind=MessageKind.INFORM,
                content=(
                    f"Không chuyển đề nghị tới {message.receiver.value}: "
                    f"{decision.reason}"
                ),
                reply_to=message.seq,
                data={**decision_data, "declined": True},
            )

        result: dict[str, Any] = {
            **update,
            "steps_taken": steps_taken + 1,
            "handled_requests": handled,
        }
        if decision.finished:
            if not set(plan) - set(completed):
                stop_reason = "completed"
            elif steps_taken >= self._orchestrator.max_steps:
                stop_reason = "step_budget"
            else:
                stop_reason = "early"
            return {
                **result,
                **outbox.update(),
                "completed_steps": completed,
                "next_agent": None,
                "finish_reason": decision.reason,
                "stop_reason": stop_reason,
            }

        agent = option.agent
        assert agent is not None
        task_data = dict(decision_data)
        if option.kind == "request" and option.request is not None:
            key = request_key(option.request)
            request_counts[key] = request_counts.get(key, 0) + 1
            task_data["feedback_seq"] = option.request.seq
            task_data["requested_by"] = option.request.sender.value
            completed = mark_stale(completed, agent)
        elif option.kind == "retry":
            retry_counts[agent.value] = retry_counts.get(agent.value, 0) + 1
            completed = mark_stale(completed, agent)
        outbox.post(
            sender=PipelineAgent.ORCHESTRATOR,
            receiver=agent,
            kind=MessageKind.TASK,
            content=option.task,
            data=task_data,
        )
        return {
            **result,
            **outbox.update(),
            "completed_steps": completed,
            "request_counts": request_counts,
            "retry_counts": retry_counts,
            "next_agent": agent,
        }

    async def _plan(
        self, state: RecommendationState, outbox: PipelineOutbox
    ) -> tuple[RequestAnalysis, list[PipelineAgent], list[JobPosting]]:
        request = (state.get("request") or "").strip()
        has_cv = bool(state.get("cv_id"))
        previous = list(state.get("previous_jobs") or [])
        previous_result = state.get("previous_result")
        user_message = outbox.post(
            sender=PipelineAgent.USER,
            receiver=PipelineAgent.ORCHESTRATOR,
            kind=MessageKind.TASK,
            content=request or "(Gửi CV, không kèm lời nhắn)",
            data={"cv_id": state.get("cv_id")},
        )

        analysis = await self._orchestrator.analyze(
            RequestContext(
                message=request,
                has_cv=has_cv,
                history=state.get("history") or [],
                previous_jobs=previous,
                previous=previous_result,
                approved_letters=state.get("approved_letters") or [],
            )
        )
        targets = resolve_target_jobs(analysis, request, previous, previous_result)
        approved = approved_letter_for(targets, state.get("approved_letters") or [])
        aspect = analysis.critique_aspect
        goals, missing = runnable_goals(
            analysis.goals,
            has_cv=has_cv,
            has_target_job=bool(targets),
            has_topic=bool(analysis.search_query or analysis.target_role),
            has_previous=previous_result is not None,
            critique_aspect=aspect,
            # The user settled on a letter for this job: ask before replacing
            # it, unless the message asks for a new version.
            letter_approved=approved is not None
            and not analysis.rewrite_approved_letter,
        )
        analysis = analysis.model_copy(update={"missing_inputs": missing})
        critique_planned = UserGoal.CRITIQUE in goals and aspect is not None
        plan = plan_steps(
            goals, has_cv=has_cv, critique_aspect=aspect if critique_planned else None
        )

        goal_text = ", ".join(USER_GOAL_LABELS[goal] for goal in analysis.goals)
        plan_text = (
            " → ".join(AGENT_NAMES[step] for step in plan)
            if plan
            else "trả lời trực tiếp"
        )
        content = (
            f"Yêu cầu: {analysis.summary} Mục tiêu: {goal_text}. Kế hoạch: {plan_text}."
        )
        if missing:
            content += (
                " Còn thiếu: "
                + ", ".join(MISSING_INPUT_TEXT[item.value] for item in missing)
                + "."
            )
        outbox.post(
            sender=PipelineAgent.ORCHESTRATOR,
            receiver=PipelineAgent.USER,
            kind=MessageKind.INFORM,
            content=content,
            status=ReportStatus.NEEDS_INPUT if missing else ReportStatus.OK,
            reply_to=user_message.seq,
            data={
                "goals": [goal.value for goal in analysis.goals],
                "plan": [step.value for step in plan],
                "missing_inputs": [item.value for item in missing],
                "target_jobs": [job.title for job in targets],
                "approved_letter_job": approved.job.title if approved else None,
                "critique_aspect": aspect.value if aspect else None,
                "source": analysis.source,
            },
        )

        # The user's objection goes to the agent that produced the result.
        if critique_planned and aspect is not None:
            owner = CRITIQUE_OWNERS[aspect]
            if owner in plan:
                outbox.post(
                    sender=PipelineAgent.USER,
                    receiver=owner,
                    kind=MessageKind.CRITIQUE,
                    content=analysis.critique or request or "(phản biện)",
                    reply_to=user_message.seq,
                    data={
                        "aspect": aspect.value,
                        "claimed_skills": analysis.claimed_skills,
                        "job_refs": analysis.job_refs,
                    },
                )
        return analysis, plan, targets

    # ------------------------------------------------------------------
    # Consulting other agents (callbacks handed to an agent)
    # ------------------------------------------------------------------
    def _cv_consultant(
        self,
        state: RecommendationState,
        outbox: PipelineOutbox,
        asker: PipelineAgent,
        box: dict[str, CVProfile],
    ) -> AskCV | None:
        cv_id = state.get("cv_id")
        if not cv_id:
            return None

        async def ask(question: str, terms: list[str]) -> tuple[CVEvidenceAnswer, CVProfile]:
            query = outbox.post(
                sender=asker,
                receiver=PipelineAgent.CV,
                kind=MessageKind.QUERY,
                content=question,
                data={"terms": terms},
            )
            try:
                result = await self._cv_agent.answer(
                    cv_id=cv_id,
                    profile=box["profile"],
                    question=question,
                    terms=terms,
                    asker=asker,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "CV Agent could not answer", extra={"error_type": type(exc).__name__}
                )
                answer = CVEvidenceAnswer(
                    found=False, answer="CV Agent không trả lời được câu hỏi này."
                )
                outbox.post(
                    sender=PipelineAgent.CV,
                    receiver=asker,
                    kind=MessageKind.ANSWER,
                    content=answer.answer,
                    status=ReportStatus.FAILED,
                    reply_to=query.seq,
                    data={"found": False, "error": _error_code(exc)},
                )
                return answer, box["profile"]
            box["profile"] = result.profile
            answer = result.answer
            outbox.post(
                sender=PipelineAgent.CV,
                receiver=asker,
                kind=MessageKind.ANSWER,
                content=answer.answer,
                status=ReportStatus.OK if answer.found else ReportStatus.NO_RESULTS,
                reply_to=query.seq,
                data={
                    "found": answer.found,
                    "evidence": answer.evidence,
                    "added_skill": answer.added_skill,
                    "reread": answer.reread,
                    "searches": result.searches,
                    "decisions": result.outcome.trace(),
                },
            )
            return answer, result.profile

        return ask

    def _demand_consultant(
        self, outbox: PipelineOutbox, location: str | None
    ) -> Callable[[list[str], str], Awaitable[list[SkillDemand]]]:
        async def ask(skills: list[str], reason: str) -> list[SkillDemand]:
            query = outbox.post(
                sender=PipelineAgent.CAREER_ADVISOR,
                receiver=PipelineAgent.JOB_SEARCH,
                kind=MessageKind.QUERY,
                content=(
                    f"Có bao nhiêu tin tuyển dụng đang yêu cầu: {', '.join(skills)}? "
                    f"({reason})"
                )[:2_000],
                data={"skills": skills},
            )
            demand = await skill_demand(
                self._job_search_service,
                skills,
                locations=[location] if location else None,
            )
            outbox.post(
                sender=PipelineAgent.JOB_SEARCH,
                receiver=PipelineAgent.CAREER_ADVISOR,
                kind=MessageKind.ANSWER,
                content=(
                    "; ".join(f"{item.skill}: {item.jobs} việc" for item in demand)
                    or "Không đếm được nhu cầu cho các kỹ năng này."
                ),
                status=ReportStatus.OK if demand else ReportStatus.NO_RESULTS,
                reply_to=query.seq,
                data={"demand": [item.model_dump(mode="json") for item in demand]},
            )
            return demand

        return ask

    def _post_critique_answer(
        self,
        outbox: PipelineOutbox,
        critique: PipelineMessage,
        response: CritiqueResponse,
    ) -> None:
        outbox.post(
            sender=response.agent,
            receiver=PipelineAgent.USER,
            kind=MessageKind.ANSWER,
            content=response.reply,
            status=(
                ReportStatus.OK
                if response.verdict != CritiqueVerdict.REJECTED
                else ReportStatus.NO_RESULTS
            ),
            reply_to=critique.seq,
            data={
                "verdict": response.verdict.value,
                "aspect": response.aspect.value,
                "evidence": response.evidence,
            },
        )

    # ------------------------------------------------------------------
    # CV Agent
    # ------------------------------------------------------------------
    async def cv_agent(self, state: RecommendationState) -> dict[str, Any]:
        cv_id = state.get("cv_id")
        if not cv_id:
            raise ValueError("The CV Agent needs an attached CV.")
        outbox = PipelineOutbox(state)
        order, feedback = work_order(outbox.messages, PipelineAgent.CV)
        critique = open_critique(outbox.messages, PipelineAgent.CV)
        analysis = state.get("analysis")
        plan = list(state.get("plan") or [])
        goals = list(analysis.goals) if analysis else []
        previous_result = state.get("previous_result")

        wants_review = UserGoal.REVIEW_CV in goals or critique is not None
        needs_review = wants_review and (
            state.get("cv_review") is None or feedback is not None or critique is not None
        )
        result = await self._cv_agent.work(
            cv_id=cv_id,
            profile=state.get("cv_profile"),
            feedback=feedback.content if feedback else None,
            needs_candidate=(
                PipelineAgent.JOB_SEARCH in plan or PipelineAgent.CAREER_ADVISOR in plan
            ),
            candidate=state.get("candidate_profile"),
            needs_review=needs_review,
            request=self._request_text(state, "Nhận xét CV của tôi."),
            critique=critique.content if critique else None,
            claimed_skills=(critique.data.get("claimed_skills") or []) if critique else [],
            previous_review=previous_result.cv_review if previous_result else None,
        )

        parts: list[str] = []
        if feedback is not None:
            parts.append(
                "Đã đọc lại CV theo phản hồi và bổ sung thông tin."
                if result.improved
                else "Đã đọc lại file CV nhưng không có thêm thông tin."
                if result.reread
                else "Giữ hồ sơ CV đã lưu (đọc lại không giúp được)."
            )
        elif result.reread:
            parts.append(
                "Đã đọc lại file CV và bổ sung thông tin."
                if result.improved
                else "Đã đọc lại file CV nhưng không có thêm thông tin."
            )
        parts.append(describe_completeness(result.completeness))
        candidate = result.candidate
        if candidate is not None and candidate is not state.get("candidate_profile"):
            parts.append(
                f"Hồ sơ: {candidate.headline}; vị trí phù hợp: "
                f"{', '.join(candidate.target_roles)}."
            )
        if result.review is not None:
            parts.append(
                f"Đánh giá CV: {result.review.overall_score:.0f}/100 "
                f"({len(result.review.improvements)} đề xuất chỉnh sửa)."
            )
        elif needs_review:
            parts.append("Không đánh giá được CV lần này.")

        if feedback is not None and not result.improved:
            status = ReportStatus.NO_RESULTS
        elif needs_review and result.review is None:
            status = ReportStatus.FAILED
        elif not result.completeness.is_sufficient:
            status = ReportStatus.LOW_QUALITY
        else:
            status = ReportStatus.OK
        outbox.post(
            sender=PipelineAgent.CV,
            receiver=PipelineAgent.ORCHESTRATOR,
            kind=MessageKind.RESULT,
            content=" ".join(parts),
            status=status,
            reply_to=order.seq if order else None,
            data={
                "source": result.loaded_from,
                "reread": result.reread,
                "improved": result.improved,
                "missing_sections": [
                    gap.value for gap in result.completeness.missing_sections
                ],
                "skills": result.completeness.skills,
                "work_experiences": result.completeness.work_experiences,
                "projects": result.completeness.projects,
                "educations": result.completeness.educations,
                "target_roles": candidate.target_roles if candidate else [],
                "search_queries": candidate.search_queries if candidate else [],
                "review_score": result.review.overall_score if result.review else None,
                "decisions": result.outcome.trace() if result.outcome else [],
            },
        )

        update: dict[str, Any] = {
            "cv_profile": result.profile,
            "cv_completeness": result.completeness,
            "candidate_profile": candidate,
        }
        errors = dict(state.get("agent_errors") or {})
        if needs_review:
            update["cv_review"] = result.review
            if result.review_error:
                errors[PipelineAgent.CV.value] = result.review_error
            else:
                errors.pop(PipelineAgent.CV.value, None)
        update["agent_errors"] = errors
        if critique is not None and result.critique is not None:
            self._post_critique_answer(outbox, critique, result.critique)
            update["critique_responses"] = with_response(
                state.get("critique_responses"), result.critique
            )

        if feedback is not None and not result.improved:
            # An unchanged CV leaves every result valid: only the Reviewer
            # has to look again.
            completed = [step for step in plan if step != PipelineAgent.REVIEWER]
        else:
            completed = mark_done(state.get("completed_steps"), PipelineAgent.CV)
        return {**update, **outbox.update(), "completed_steps": completed}

    # ------------------------------------------------------------------
    # Job Search Agent
    # ------------------------------------------------------------------
    async def search_jobs(self, state: RecommendationState) -> dict[str, Any]:
        cv_profile = state.get("cv_profile")
        candidate = state.get("candidate_profile") or (
            CandidateProfiler.rule_profile(cv_profile) if cv_profile else None
        )
        analysis = state.get("analysis")
        outbox = PipelineOutbox(state)
        order, feedback = work_order(outbox.messages, PipelineAgent.JOB_SEARCH)
        # The user's objection to the jobs shown holds for every search of
        # this run, not only the first one (a Reviewer's retry included).
        critique = latest_message(
            outbox.messages,
            receiver=PipelineAgent.JOB_SEARCH,
            kinds=(MessageKind.CRITIQUE,),
        )
        earlier_response = next(
            (
                item
                for item in state.get("critique_responses") or []
                if item.agent == PipelineAgent.JOB_SEARCH
            ),
            None,
        )

        rounds = list(state.get("search_rounds") or [])
        found_before = list(state.get("found_jobs") or [])
        # Jobs the user named stay; a regular pass (first run, or after the
        # CV changed) replaces the searched ones, a feedback round adds to them.
        named = [item for item in found_before if item.job.origin != "search"]
        previous = found_before if feedback else named
        seen_ids = {item.job.job_id for item in previous}
        if feedback:
            seen_ids |= {item.job.job_id for item in state.get("parsed_jobs") or []}
        if critique:
            # The user disputed the jobs shown: do not show them again.
            seen_ids |= {job.job_id for job in state.get("previous_jobs") or []}
        round_number = len(rounds) + 1
        query = self._choose_query(
            candidate,
            analysis,
            rounds,
            feedback,
            state.get("request") or "",
            # The user said what kind of job they want: the CV's own roles
            # are not a fallback query.
            use_profile=critique is None,
        )
        request = JobSearchRequest(
            query=query,
            filters=JobSearchFilters(),
            page=1,
            page_size=self._search_page_size,
        )
        context = build_job_search_context(cv_profile) if cv_profile else None
        note = "\n".join(
            part
            for part in (
                feedback.content if feedback else None,
                f"Người dùng phản biện kết quả trước: {critique.content}"
                if critique
                else None,
            )
            if part
        ) or None

        attempts = 1
        decisions: list[dict[str, Any]] = []
        error: str | None = None
        result: JobSearchResult | None = None
        try:
            if self._job_search_agent is not None:
                outcome = await self._job_search_agent.run(
                    request, context=context, feedback=note
                )
                result = outcome.result
                attempts = max(1, len(outcome.trace.attempts))
                decisions = [
                    {"attempt": item.attempt, "query": item.query, "total": item.total}
                    for item in outcome.trace.attempts
                ]
            else:
                result = await self._job_search_service.search(request, context=context)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = _error_code(exc)
            logger.warning(
                "Job search failed in the assistant workflow",
                extra={"error_type": type(exc).__name__},
            )

        hits = list(result.items) if result is not None else []
        new_jobs = [
            FoundJob(
                job=JobPosting.from_normalized(hit.job),
                search_round=round_number,
                search_rank=rank,
                search_score=hit.score.final,
            )
            for rank, hit in enumerate(
                (hit for hit in hits if hit.job.job_id not in seen_ids), start=1
            )
        ]
        found = previous + new_jobs
        rounds.append(
            SearchRound(
                round=round_number,
                query=result.query if result is not None else query,
                total=result.total if result is not None else 0,
                returned=len(hits),
                new_jobs=len(new_jobs),
                attempts=attempts,
                feedback=note,
            )
        )

        # JD Parser tool: requirement lists of the jobs not parsed yet.
        if feedback:
            parsed = list(state.get("parsed_jobs") or [])
        else:
            kept = {item.job.job_id for item in named}
            parsed = [
                item for item in state.get("parsed_jobs") or [] if item.job.job_id in kept
            ]
        done = {item.job.job_id for item in parsed}
        new_parsed = self._jd_parser.parse_many(
            [item for item in found if item.job.job_id not in done]
        )
        parsed.extend(new_parsed)
        searched = [item for item in parsed if item.job.origin == "search"]
        usable = sum(item.quality.is_sufficient for item in searched)

        if error is not None:
            content = f"Tìm kiếm với truy vấn '{query}' bị lỗi ({error})."
            status = ReportStatus.FAILED
        else:
            content = (
                f"Vòng tìm kiếm {round_number}, truy vấn '{query}': "
                f"{len(hits)} việc, {len(new_jobs)} việc mới"
                + (f" sau {attempts} lần tìm" if attempts > 1 else "")
                + f". {usable}/{len(searched)} JD đủ dữ liệu để so khớp."
            )
            if not new_jobs:
                status = ReportStatus.NO_RESULTS
            elif usable < self._min_usable_jds:
                status = ReportStatus.LOW_QUALITY
            else:
                status = ReportStatus.OK
        outbox.post(
            sender=PipelineAgent.JOB_SEARCH,
            receiver=PipelineAgent.ORCHESTRATOR,
            kind=MessageKind.RESULT,
            content=content,
            status=status,
            reply_to=order.seq if order else None,
            data={
                "round": round_number,
                "query": query,
                "returned": len(hits),
                "new_jobs": len(new_jobs),
                "attempts": attempts,
                "usable": usable,
                "requested_by": feedback.sender.value if feedback else None,
                "titles": [item.job.title for item in new_jobs[:5]],
                "decisions": decisions,
            },
        )

        update: dict[str, Any] = {
            **outbox.update(),
            "search_rounds": rounds,
            "found_jobs": found,
            "parsed_jobs": parsed,
            "completed_steps": mark_done(
                state.get("completed_steps"), PipelineAgent.JOB_SEARCH
            ),
        }
        if not feedback:
            kept = {item.job.job_id for item in named}
            update["match_outcomes"] = [
                item
                for item in state.get("match_outcomes") or []
                if item.job_id in kept
            ]
        # Answer the critique; answer again when a later round of this run
        # finds the jobs the first one could not.
        if critique is not None and (
            earlier_response is None
            or (earlier_response.verdict != CritiqueVerdict.ACCEPTED and new_jobs)
        ):
            response = self._search_critique_response(critique, new_jobs, query)
            self._post_critique_answer(outbox, critique, response)
            update["messages"] = outbox.messages
            update["critique_responses"] = with_response(
                state.get("critique_responses"), response
            )
        return update

    @staticmethod
    def _search_critique_response(
        critique: PipelineMessage, new_jobs: Sequence[FoundJob], query: str
    ) -> CritiqueResponse:
        if new_jobs:
            titles = ", ".join(dict.fromkeys(item.job.title for item in new_jobs[:3]))
            return CritiqueResponse(
                agent=PipelineAgent.JOB_SEARCH,
                aspect=CritiqueAspect.JOB_PREFERENCE,
                verdict=CritiqueVerdict.ACCEPTED,
                reply=(
                    f"Mình đã tìm lại theo ý bạn (truy vấn '{query}') và có "
                    f"{len(new_jobs)} việc mới, ví dụ: {titles}."
                )[:1_000],
                evidence=[item.job.title for item in new_jobs[:3]],
            )
        return CritiqueResponse(
            agent=PipelineAgent.JOB_SEARCH,
            aspect=CritiqueAspect.JOB_PREFERENCE,
            verdict=CritiqueVerdict.PARTIAL,
            reply=(
                f"Mình đồng ý tìm lại theo ý bạn (truy vấn '{query}') nhưng kho "
                "việc làm hiện chưa có tin mới phù hợp hơn; bạn thử nới điều kiện "
                "(địa điểm, hình thức làm việc) nhé."
            )[:1_000],
        )

    @staticmethod
    def _choose_query(
        candidate: CandidateProfile | None,
        analysis: RequestAnalysis | None,
        rounds: Sequence[SearchRound],
        feedback: PipelineMessage | None,
        request: str,
        *,
        use_profile: bool = True,
    ) -> str:
        location = analysis.location if analysis else None

        def with_location(query: str) -> str:
            if location and location.casefold() not in query.casefold():
                return f"{query} {location}"[:300]
            return query[:300]

        asked: list[str] = []
        if analysis is not None:
            if analysis.search_query:
                asked.append(analysis.search_query)
            if analysis.target_role and UserGoal.CAREER_PLAN in analysis.goals:
                asked.insert(0, analysis.target_role)
            elif analysis.target_role:
                asked.append(analysis.target_role)
        profile_queries = (
            [*candidate.search_queries, *candidate.target_roles]
            if candidate and (use_profile or not asked)
            else []
        )
        options = [*asked, *profile_queries] or [request[:200] or "việc làm"]

        if feedback is None:
            return with_location(options[0])
        suggested = str(feedback.data.get("search_query") or "").strip()
        if suggested:
            return with_location(suggested)
        used = {item.query.casefold() for item in rounds}
        for query in options:
            if with_location(query).casefold() not in used:
                return with_location(query)
        return with_location(options[-1])

    # ------------------------------------------------------------------
    # Matching Agent
    # ------------------------------------------------------------------
    async def match_jobs(self, state: RecommendationState) -> dict[str, Any]:
        cv_profile = _ensure_cv_profile(state)
        outbox = PipelineOutbox(state)
        order, feedback = work_order(outbox.messages, PipelineAgent.MATCHING)
        critique = open_critique(outbox.messages, PipelineAgent.MATCHING)
        analysis = state.get("analysis")
        plan = list(state.get("plan") or [])

        # JD Parser tool for the jobs the user named (found jobs are parsed
        # by the Job Search Agent).
        parsed_list = list(state.get("parsed_jobs") or [])
        done = {item.job.job_id for item in parsed_list}
        parsed_list.extend(
            self._jd_parser.parse_many(
                [
                    item
                    for item in state.get("found_jobs") or []
                    if item.job.job_id not in done
                ]
            )
        )
        parsed = {item.job.job_id: item for item in parsed_list}
        outcomes = {item.job_id: item for item in state.get("match_outcomes") or []}

        reviewer_ids = (
            [job_id for job_id in feedback.data.get("job_ids") or [] if job_id in parsed]
            if feedback is not None
            else []
        )
        if reviewer_ids:
            targets = [parsed[job_id] for job_id in dict.fromkeys(reviewer_ids)]
        else:
            pending = [
                item for item in parsed.values() if item.job.job_id not in outcomes
            ]
            # Jobs the user named are always matched; found jobs only when
            # their description holds enough data.
            named = [item for item in pending if item.job.origin != "search"]
            searched = [
                item
                for item in pending
                if item.job.origin == "search" and item.quality.is_sufficient
            ]
            targets = [*named, *searched[: self._max_matches]]

        previous_result = state.get("previous_result")
        previous_scores = (
            {
                job.job_id: job.overall_score
                for job in previous_result.recommended_jobs
                if job.job_id in parsed
            }
            if critique is not None and previous_result is not None
            else {}
        )
        candidate = state.get("candidate_profile")
        rounds = list(state.get("search_rounds") or [])
        request_counts = state.get("request_counts") or {}
        search_key = f"{PipelineAgent.MATCHING.value}>{PipelineAgent.JOB_SEARCH.value}"
        box = {"profile": cv_profile}
        ctx = MatchingContext(
            cv_profile=cv_profile,
            parsed_jobs=list(parsed.values()),
            outcomes=outcomes,
            targets=targets,
            feedback=feedback.content if feedback else None,
            critique=critique.content if critique else None,
            claimed_skills=(critique.data.get("claimed_skills") or []) if critique else [],
            previous_scores=previous_scores,
            can_request_search=(
                PipelineAgent.JOB_SEARCH in plan
                and request_counts.get(search_key, 0)
                < self._orchestrator.max_peer_requests
            ),
            search_queries=(
                [*candidate.search_queries, *candidate.target_roles] if candidate else []
            ),
            used_queries=[item.query for item in rounds],
            request=analysis.summary if analysis else "",
        )
        run = await self._matching_agent.run(
            ctx,
            ask_cv=self._cv_consultant(state, outbox, PipelineAgent.MATCHING, box),
        )

        scored = run.scored
        succeeded = [item for item in scored if item.status == MatchOutcomeStatus.SUCCESS]
        failed = len(scored) - len(succeeded)
        best = max(
            (item for item in run.outcomes.values() if item.match is not None),
            key=lambda item: item.match.overall_score,  # type: ignore[union-attr]
            default=None,
        )
        best_text = ""
        if best is not None and best.match is not None and best.job_id in parsed:
            job = parsed[best.job_id].job
            where = f" tại {job.company}" if job.company else ""
            best_text = f" Phù hợp nhất: {job.title}{where} ({best.match.overall_score:.0f}/100)."
        prefix = (
            f"So khớp lại theo phản hồi của {feedback.sender.value}: "
            if feedback is not None
            else ""
        )
        content = (
            f"{prefix}{len(scored)} việc được so khớp, {len(succeeded)} thành công, "
            f"{failed} lỗi.{best_text}"
            if scored
            else "Không có JD đủ dữ liệu để so khớp."
        )
        if run.verifications:
            confirmed = sum(item.found for item in run.verifications)
            content += (
                f" Đã hỏi CV Agent {len(run.verifications)} lần, "
                f"{confirmed} yêu cầu có bằng chứng trong CV."
            )
        if run.search_request is not None:
            content += f" Đề nghị Job Search tìm lại: '{run.search_request.query}'."
        outbox.post(
            sender=PipelineAgent.MATCHING,
            receiver=PipelineAgent.ORCHESTRATOR,
            kind=MessageKind.RESULT,
            content=content,
            status=(
                ReportStatus.NO_RESULTS
                if not scored
                else ReportStatus.LOW_QUALITY
                if run.search_request is not None or (failed and succeeded)
                else ReportStatus.OK
                if not failed
                else ReportStatus.FAILED
            ),
            reply_to=order.seq if order else None,
            data={
                "matched": len(succeeded),
                "failed": failed,
                "scores": [
                    {
                        "title": parsed[item.job_id].job.title,
                        "score": round(item.match.overall_score, 1),
                    }
                    for item in run.outcomes.values()
                    if item.match is not None and item.job_id in parsed
                ][:10],
                "verifications": [
                    {
                        "requirement": item.requirement,
                        "found": item.found,
                        "score_before": item.score_before,
                        "score_after": item.score_after,
                    }
                    for item in run.verifications
                ],
                "decisions": run.outcome.trace() if run.outcome else [],
            },
        )
        if run.search_request is not None:
            outbox.post(
                sender=PipelineAgent.MATCHING,
                receiver=PipelineAgent.JOB_SEARCH,
                kind=MessageKind.FEEDBACK,
                content=run.search_request.reason,
                status=ReportStatus.LOW_QUALITY,
                data={"search_query": run.search_request.query},
            )

        update: dict[str, Any] = {
            "match_outcomes": list(run.outcomes.values()),
            "parsed_jobs": list(parsed.values()),
            "completed_steps": mark_done(
                state.get("completed_steps"), PipelineAgent.MATCHING
            ),
        }
        if box["profile"] is not cv_profile:
            update["cv_profile"] = box["profile"]
            update["cv_completeness"] = assess_completeness(box["profile"])
        if critique is not None and run.critique is not None:
            self._post_critique_answer(outbox, critique, run.critique)
            update["critique_responses"] = with_response(
                state.get("critique_responses"), run.critique
            )
        return {**update, **outbox.update()}

    # ------------------------------------------------------------------
    # Career Advisor Agent
    # ------------------------------------------------------------------
    async def advise_career(self, state: RecommendationState) -> dict[str, Any]:
        outbox = PipelineOutbox(state)
        order, _feedback = work_order(outbox.messages, PipelineAgent.CAREER_ADVISOR)
        critique = open_critique(outbox.messages, PipelineAgent.CAREER_ADVISOR)
        errors = dict(state.get("agent_errors") or {})
        analysis = state.get("analysis")
        matches = sorted(
            (
                item.match
                for item in state.get("match_outcomes") or []
                if item.status == MatchOutcomeStatus.SUCCESS and item.match is not None
            ),
            key=lambda match: match.overall_score,
            reverse=True,
        )
        role = analysis.target_role if analysis else None
        notes, top_skills = market_summary(state.get("parsed_jobs") or [], role)
        previous_result = state.get("previous_result")
        previous_plan = previous_result.career_plan if previous_result else None
        candidate = state.get("candidate_profile")
        update: dict[str, Any] = {}

        if self._career_advisor is None:
            errors[PipelineAgent.CAREER_ADVISOR.value] = "NOT_CONFIGURED"
            content = "Career Advisor chưa được cấu hình."
            status = ReportStatus.FAILED
            plan = None
            demand: list[SkillDemand] = []
            outlooks: list[MarketOutlook] = []
            decisions: list[dict[str, str]] = []
        else:
            run = await self._career_advisor.run(
                CareerContext(
                    request=self._request_text(
                        state, "Tôi nên học gì để phát triển sự nghiệp?"
                    ),
                    cv_profile=state.get("cv_profile"),
                    matches=matches[:3],
                    market_notes=notes,
                    market_skills=top_skills,
                    role=role,
                    critique=critique.content if critique else None,
                    claimed_skills=(
                        (critique.data.get("claimed_skills") or []) if critique else []
                    ),
                    previous_priorities=(
                        previous_plan.top_priority_skills if previous_plan else []
                    ),
                    candidate_roles=candidate.target_roles if candidate else [],
                ),
                ask_demand=self._demand_consultant(
                    outbox, analysis.location if analysis else None
                ),
            )
            plan, demand, outlooks = run.plan, run.demand, run.outlooks
            decisions = run.outcome.trace() if run.outcome else []
            if run.error:
                errors[PipelineAgent.CAREER_ADVISOR.value] = run.error
            else:
                errors.pop(PipelineAgent.CAREER_ADVISOR.value, None)
            if plan is not None:
                content = (
                    f"Lộ trình {len(plan.roadmap)} giai đoạn, "
                    f"{len(plan.skill_gaps)} kỹ năng cần bổ sung, "
                    f"{len(plan.recommended_roles)} vị trí gợi ý."
                    + (f" Ưu tiên: {', '.join(run.priority)}." if run.priority else "")
                    + (
                        " Số liệu thị trường: "
                        + ", ".join(
                            f"{item.role} ({item.jobs} tin)" for item in outlooks
                        )
                        + "."
                        if outlooks
                        else ""
                    )
                )
                status = ReportStatus.OK
            else:
                content = "Không lập được lộ trình nghề nghiệp lần này."
                status = ReportStatus.FAILED
            if critique is not None and run.critique is not None:
                self._post_critique_answer(outbox, critique, run.critique)
                update["critique_responses"] = with_response(
                    state.get("critique_responses"), run.critique
                )

        outbox.post(
            sender=PipelineAgent.CAREER_ADVISOR,
            receiver=PipelineAgent.ORCHESTRATOR,
            kind=MessageKind.RESULT,
            content=content,
            status=status,
            reply_to=order.seq if order else None,
            data={
                "matches_used": len(matches[:3]),
                "market_notes": notes,
                "market_demand": [item.model_dump(mode="json") for item in demand],
                "market_outlook": [
                    item.model_dump(mode="json") for item in outlooks
                ],
                "error": errors.get(PipelineAgent.CAREER_ADVISOR.value),
                "decisions": decisions,
            },
        )
        return {
            **update,
            **outbox.update(),
            "career_plan": plan,
            "market_demand": demand,
            "market_outlook": outlooks,
            "agent_errors": errors,
            "completed_steps": mark_done(
                state.get("completed_steps"), PipelineAgent.CAREER_ADVISOR
            ),
        }

    # ------------------------------------------------------------------
    # Cover Letter Writer Agent
    # ------------------------------------------------------------------
    async def write_cover_letter(self, state: RecommendationState) -> dict[str, Any]:
        cv_profile = _ensure_cv_profile(state)
        outbox = PipelineOutbox(state)
        order, feedback = work_order(outbox.messages, PipelineAgent.COVER_LETTER_WRITER)
        critique = open_critique(outbox.messages, PipelineAgent.COVER_LETTER_WRITER)
        errors = dict(state.get("agent_errors") or {})
        targets = list(state.get("target_jobs") or [])
        job = targets[0] if targets else None
        update: dict[str, Any] = {}
        box = {"profile": cv_profile}

        if self._cover_letter_writer is None:
            letter = None
            error: str | None = "NOT_CONFIGURED"
            run = None
        else:
            run = await self._cover_letter_writer.run(
                LetterContext(
                    cv_profile=cv_profile,
                    job=job,
                    request=self._request_text(
                        state, "Viết thư ứng tuyển cho công việc này."
                    ),
                    feedback=feedback.content if feedback else None,
                    critique=critique.content if critique else None,
                    claimed_skills=(
                        (critique.data.get("claimed_skills") or []) if critique else []
                    ),
                ),
                ask_cv=self._cv_consultant(
                    state, outbox, PipelineAgent.COVER_LETTER_WRITER, box
                ),
            )
            letter, error = run.letter, run.error
        if error:
            errors[PipelineAgent.COVER_LETTER_WRITER.value] = error
        else:
            errors.pop(PipelineAgent.COVER_LETTER_WRITER.value, None)

        if letter is not None:
            content = (
                f"Đã viết thư ứng tuyển cho {job.title if job else 'công việc'} "
                f"({letter.word_count} từ)"
            )
            if run is not None and run.checks:
                content += f", hỏi CV Agent {len(run.checks)} lần"
            if run is not None and run.revisions:
                content += f", viết lại {len(run.revisions)} lần"
            content += (
                f"; còn {len(letter.grounding_warnings)} cảnh báo bám CV."
                if letter.grounding_warnings
                else "."
            )
            status = (
                ReportStatus.LOW_QUALITY
                if letter.grounding_warnings
                else ReportStatus.OK
            )
        else:
            content = "Không viết được thư ứng tuyển lần này."
            status = ReportStatus.FAILED
        outbox.post(
            sender=PipelineAgent.COVER_LETTER_WRITER,
            receiver=PipelineAgent.ORCHESTRATOR,
            kind=MessageKind.RESULT,
            content=content,
            status=status,
            reply_to=order.seq if order else None,
            data={
                "job": job.title if job else None,
                "grounding_warnings": letter.grounding_warnings if letter else [],
                "claims_checked": [
                    {"claim": check.claim, "found": check.found}
                    for check in (run.checks if run else [])
                ],
                "revisions": len(run.revisions) if run else 0,
                "error": errors.get(PipelineAgent.COVER_LETTER_WRITER.value),
                "decisions": run.outcome.trace() if run and run.outcome else [],
            },
        )
        if box["profile"] is not cv_profile:
            update["cv_profile"] = box["profile"]
            update["cv_completeness"] = assess_completeness(box["profile"])
        if critique is not None and run is not None and run.critique is not None:
            self._post_critique_answer(outbox, critique, run.critique)
            update["critique_responses"] = with_response(
                state.get("critique_responses"), run.critique
            )
        return {
            **update,
            **outbox.update(),
            "cover_letter": letter,
            "cover_letter_job": job,
            "agent_errors": errors,
            "completed_steps": mark_done(
                state.get("completed_steps"), PipelineAgent.COVER_LETTER_WRITER
            ),
        }

    @staticmethod
    def _request_text(state: RecommendationState, default: str) -> str:
        analysis = state.get("analysis")
        request = (state.get("request") or "").strip()
        if analysis is not None and analysis.jd_in_message:
            # The message is mostly the pasted JD: use the restated request.
            request = analysis.summary
        return (request or default)[:2_000]

    # ------------------------------------------------------------------
    # Reviewer Agent
    # ------------------------------------------------------------------
    def _reviewer_view(self, state: RecommendationState) -> ReviewerView:
        reviews = state.get("reviews") or []
        counts = state.get("revision_counts") or {}
        cv_profile = state.get("cv_profile")
        analysis = state.get("analysis")
        return ReviewerView(
            round=len(reviews) + 1,
            completeness=state.get("cv_completeness")
            or (assess_completeness(cv_profile) if cv_profile else None),
            candidate=state.get("candidate_profile"),
            search_rounds=state.get("search_rounds") or [],
            parsed_jobs=state.get("parsed_jobs") or [],
            outcomes=state.get("match_outcomes") or [],
            remaining={
                target: self._max_revisions - counts.get(target.value, 0)
                for target in ReviewTarget
            },
            min_usable_jds=self._min_usable_jds,
            plan=state.get("plan") or [],
            request=analysis.summary if analysis else "",
            cover_letter=state.get("cover_letter"),
            agent_errors=state.get("agent_errors") or {},
        )

    async def review(self, state: RecommendationState) -> dict[str, Any]:
        outbox = PipelineOutbox(state)
        order, _feedback = work_order(outbox.messages, PipelineAgent.REVIEWER)
        reviews = list(state.get("reviews") or [])
        counts = dict(state.get("revision_counts") or {})
        cv_profile = state.get("cv_profile")
        box = {"profile": cv_profile} if cv_profile is not None else {}

        decision = await self._reviewer.review(
            self._reviewer_view(state),
            ask_cv=(
                self._cv_consultant(state, outbox, PipelineAgent.REVIEWER, box)
                if cv_profile is not None
                else None
            ),
        )
        reviews.append(decision)
        issues = [
            {"target": issue.target.value, "code": issue.code, "message": issue.message}
            for issue in decision.issues
        ]
        data: dict[str, Any] = {
            "round": decision.round,
            "approved": decision.approved,
            "source": decision.source.value,
            "issues": issues,
            "checks": decision.checks,
            "decisions": decision.trace,
        }
        update: dict[str, Any] = {"reviews": reviews}
        if box and box["profile"] is not cv_profile:
            update["cv_profile"] = box["profile"]
            update["cv_completeness"] = assess_completeness(box["profile"])

        if decision.approved or decision.target is None:
            if decision.user_question:
                # Weak results only the user can improve: the question goes
                # to the user with the answer.
                outbox.post(
                    sender=PipelineAgent.REVIEWER,
                    receiver=PipelineAgent.USER,
                    kind=MessageKind.QUERY,
                    content=decision.user_question,
                    status=ReportStatus.NEEDS_INPUT,
                    reply_to=order.seq if order else None,
                    data={"reason": decision.reason, "source": decision.source.value},
                )
            outbox.post(
                sender=PipelineAgent.REVIEWER,
                receiver=PipelineAgent.ORCHESTRATOR,
                kind=MessageKind.RESULT,
                content=(
                    f"Kết quả còn yếu, cần người dùng định hướng. {decision.reason}"
                    if decision.user_question
                    else f"Chất lượng đạt yêu cầu. {decision.reason}"
                )[:2_000],
                status=(
                    ReportStatus.NEEDS_INPUT if decision.user_question else ReportStatus.OK
                ),
                reply_to=order.seq if order else None,
                data={**data, "user_question": decision.user_question},
            )
            return {
                **update,
                **outbox.update(),
                "next_agent": PipelineAgent.ORCHESTRATOR,
                "completed_steps": mark_done(
                    state.get("completed_steps"), PipelineAgent.REVIEWER
                ),
            }

        target = PipelineAgent(decision.target.value)
        counts[decision.target.value] = counts.get(decision.target.value, 0) + 1
        outbox.post(
            sender=PipelineAgent.REVIEWER,
            receiver=target,
            kind=MessageKind.FEEDBACK,
            content=decision.reason,
            status=ReportStatus.LOW_QUALITY,
            reply_to=order.seq if order else None,
            data={
                **data,
                "job_ids": decision.job_ids,
                "search_query": decision.search_query,
            },
        )
        completed = mark_stale(state.get("completed_steps"), target)
        return {
            **update,
            **outbox.update(),
            "revision_counts": counts,
            "next_agent": target,
            # The target and everything that depends on it must run again.
            "completed_steps": completed,
        }

    # ------------------------------------------------------------------
    # Orchestrator: weak results and limits
    # ------------------------------------------------------------------
    @staticmethod
    def _unfinished(state: RecommendationState) -> list[str]:
        """The planned work steps that did not finish, as the user reads them."""
        done = set(state.get("completed_steps") or [])
        return [
            STEP_LABELS[step]
            for step in state.get("plan") or []
            if step in STEP_LABELS and step not in done
        ]

    def _limitations(self, state: RecommendationState) -> list[str]:
        """Why the answer may be incomplete: a limit the run stopped at."""
        stop = state.get("stop_reason")
        left = self._unfinished(state)
        if stop == "step_budget":
            unchecked = PipelineAgent.REVIEWER in (
                state.get("plan") or []
            ) and PipelineAgent.REVIEWER not in (state.get("completed_steps") or [])
            return [
                "Mình đã dùng hết số bước xử lý cho một tin nhắn nên dừng ở đây; "
                "kết quả trên là phần đã hoàn thành"
                + (f" (chưa xong: {', '.join(left)})" if left else "")
                + (" và chưa được kiểm tra chất lượng lần cuối" if unchecked else "")
                + "."
            ]
        if stop == "early" and left:
            return [
                f"Mình dừng trước bước {', '.join(left)} vì bước trước không có "
                "kết quả dùng được."
            ]
        return []

    @staticmethod
    def _letter_notes(state: RecommendationState) -> list[str]:
        """A new letter for a job whose letter the user approved: the
        approved one stays in the earlier message."""
        job = state.get("cover_letter_job")
        if state.get("cover_letter") is None or job is None:
            return []
        if approved_letter_for([job], state.get("approved_letters") or []) is None:
            return []
        return [
            f"Bạn đã duyệt một thư cho {job.title} ở tin nhắn trước; bản đó vẫn "
            "được giữ nguyên. Bản mới dưới đây chưa được duyệt, bạn bấm Duyệt "
            "nếu chọn bản này."
        ]

    def _follow_up_question(self, state: RecommendationState) -> str | None:
        """The one question that lets the user steer the next message, when
        the results are weak or the run stopped at a limit."""
        analysis = state.get("analysis")
        if analysis is not None and analysis.missing_inputs:
            return None  # the answer already asks for the missing input
        reviews = state.get("reviews") or []
        last = reviews[-1] if reviews else None
        if last is not None and last.approved and last.user_question:
            return last.user_question
        if state.get("stop_reason") not in ("step_budget", "early"):
            return None
        # The Reviewer did not get to ask: the same rules ask instead.
        view = self._reviewer_view(state)
        question = rule_user_question(view, find_issues(view))
        if question is not None:
            return question
        left = self._unfinished(state)
        return f"Bạn có muốn mình làm tiếp phần {', '.join(left)} không?" if left else None

    # ------------------------------------------------------------------
    # Orchestrator: the answer (AnswerComposer tool)
    # ------------------------------------------------------------------
    async def compose_answer(self, state: RecommendationState) -> dict[str, Any]:
        outbox = PipelineOutbox(state)
        cv_profile = state.get("cv_profile")
        candidate = state.get("candidate_profile")
        if candidate is None and cv_profile is not None:
            candidate = CandidateProfiler.rule_profile(cv_profile)
        parsed = state.get("parsed_jobs") or []
        outcomes = state.get("match_outcomes") or []
        stats = RecommendationStats(
            search_rounds=len(state.get("search_rounds") or []),
            jobs_found=sum(
                item.job.origin == "search" for item in state.get("found_jobs") or []
            ),
            jds_parsed=len(parsed),
            usable_jds=sum(item.quality.is_sufficient for item in parsed),
            jobs_matched=sum(
                item.status == MatchOutcomeStatus.SUCCESS for item in outcomes
            ),
            match_failures=sum(
                item.status != MatchOutcomeStatus.SUCCESS for item in outcomes
            ),
        )
        result = await self._composer.recommend(
            request=state.get("request") or "",
            analysis=state.get("analysis"),
            history=state.get("history") or [],
            previous_jobs=state.get("previous_jobs") or [],
            plan=state.get("plan") or [],
            candidate=candidate,
            completeness=state.get("cv_completeness")
            or (assess_completeness(cv_profile) if cv_profile else None),
            parsed_jobs=parsed,
            outcomes=outcomes,
            reviews=state.get("reviews") or [],
            stats=stats,
            cv_review=state.get("cv_review"),
            career_plan=state.get("career_plan"),
            cover_letter=state.get("cover_letter"),
            cover_letter_job=state.get("cover_letter_job"),
            market_demand=state.get("market_demand") or [],
            market_outlook=state.get("market_outlook") or [],
            critique_responses=state.get("critique_responses") or [],
            exchanges=agent_exchanges(outbox.messages),
            agent_errors=state.get("agent_errors") or {},
            limitations=[*self._limitations(state), *self._letter_notes(state)],
            follow_up_question=self._follow_up_question(state),
        )
        outbox.post(
            sender=PipelineAgent.ORCHESTRATOR,
            receiver=PipelineAgent.USER,
            kind=MessageKind.FINAL,
            content=result.headline,
            status=ReportStatus.OK,
            data={
                "reason": state.get("finish_reason"),
                "recommended_jobs": len(result.recommended_jobs),
                "job_listings": len(result.job_listings),
                "critique_responses": len(result.critique_responses),
                "generated_by": result.generated_by,
                "stop_reason": state.get("stop_reason"),
                "follow_up_question": result.follow_up_question,
            },
        )
        return {
            **outbox.update(),
            "final_recommendation": result,
            "next_agent": None,
        }

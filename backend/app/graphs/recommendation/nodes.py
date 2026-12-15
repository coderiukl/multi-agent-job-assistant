"""Nodes of the job assistant workflow: one node per agent.

Every node reads the shared state, does its agent's work, posts its messages
to the shared log and returns a state update. Workers answer the message
that set them to work (the Orchestrator's task or the Reviewer's feedback)
and report to the Orchestrator.
"""

import asyncio
import logging
from collections import Counter
from collections.abc import Sequence
from typing import Any, Protocol

from app.agents.candidate_profiler_agent import CandidateProfilerAgent
from app.agents.final_recommendation_agent import FinalRecommendationAgent
from app.agents.jd_parser_agent import JDParserAgent
from app.agents.job_search_agent import JobSearchAgent
from app.agents.orchestrator_agent import (
    OrchestratorAgent,
    RequestContext,
    plan_steps,
    runnable_goals,
)
from app.agents.reviewer_agent import ReviewerAgent, ReviewerView
from app.core.exceptions import AppException, ResourceNotFoundException
from app.graphs.recommendation.state import RecommendationState
from app.repositories.cv import CVRepository
from app.schemas.agent_protocol import MessageKind, ReportStatus
from app.schemas.career_advice import CareerAdviceInput, CareerAdviceResult
from app.schemas.cover_letter import CoverLetterInput, CoverLetterResult
from app.schemas.cv_analysis import CVAnalysisInput, CVAnalysisResult
from app.schemas.cv_profile import CVProfile
from app.schemas.job_matching import JobMatchingInput, JobMatchingResult
from app.schemas.job_search import JobSearchFilters, JobSearchRequest, JobSearchResult
from app.schemas.job_search_context import JobSearchContext
from app.schemas.recommendation import (
    CV_SECTION_GAP_LABELS,
    PIPELINE_STEPS,
    USER_GOAL_LABELS,
    CandidateProfile,
    CVCompleteness,
    CVSectionGap,
    FoundJob,
    JobMatchOutcome,
    JobPosting,
    MatchOutcomeStatus,
    ParsedJob,
    PipelineAgent,
    PipelineMessage,
    RecommendationStats,
    RequestAnalysis,
    ReviewTarget,
    SearchRound,
    UserGoal,
    downstream_of,
)
from app.services.job_search_context import build_job_search_context
from app.utils.pipeline_messages import PipelineOutbox, latest_message

logger = logging.getLogger(__name__)

AGENT_NAMES: dict[PipelineAgent, str] = {
    PipelineAgent.CV_PARSER: "CV Parser",
    PipelineAgent.CANDIDATE_PROFILER: "Candidate Profiler",
    PipelineAgent.JOB_SEARCH: "Job Search",
    PipelineAgent.JD_PARSER: "JD Parser",
    PipelineAgent.MATCHING: "Matching",
    PipelineAgent.CV_ANALYST: "CV Analyst",
    PipelineAgent.CAREER_ADVISOR: "Career Advisor",
    PipelineAgent.COVER_LETTER_WRITER: "Cover Letter Writer",
    PipelineAgent.REVIEWER: "Reviewer",
}

MISSING_INPUT_TEXT = {
    "cv": "CV",
    "job_description": "JD hoặc công việc cụ thể",
    "search_topic": "loại công việc muốn tìm",
}


class CVReparser(Protocol):
    async def reparse(
        self, cv_id: str, *, feedback: str | None
    ) -> CVProfile | None: ...


class JobSearchExecutor(Protocol):
    async def search(
        self, request: JobSearchRequest, *, context: JobSearchContext | None = None
    ) -> JobSearchResult: ...


class JobMatcher(Protocol):
    async def match(self, matching_input: JobMatchingInput) -> JobMatchingResult: ...


class CVAnalyzer(Protocol):
    async def analyze(self, analysis_input: CVAnalysisInput) -> CVAnalysisResult: ...


class CareerAdvisor(Protocol):
    async def advise(self, advice_input: CareerAdviceInput) -> CareerAdviceResult: ...


class CoverLetterGenerator(Protocol):
    async def generate(self, letter_input: CoverLetterInput) -> CoverLetterResult: ...


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------
def assess_completeness(profile: CVProfile) -> CVCompleteness:
    missing: list[CVSectionGap] = []
    if not profile.skills:
        missing.append(CVSectionGap.SKILLS)
    if not profile.work_experiences and not profile.projects:
        missing.append(CVSectionGap.EXPERIENCE_OR_PROJECTS)
    if not profile.educations:
        missing.append(CVSectionGap.EDUCATION)
    return CVCompleteness(
        skills=len(profile.skills),
        work_experiences=len(profile.work_experiences),
        projects=len(profile.projects),
        educations=len(profile.educations),
        certifications=len(profile.certifications),
        languages=len(profile.languages),
        has_summary=bool(profile.professional_summary),
        needs_review=profile.needs_review,
        missing_sections=missing,
    )


def _profile_size(profile: CVProfile) -> int:
    return (
        len(profile.skills)
        + len(profile.work_experiences)
        + len(profile.projects)
        + len(profile.educations)
        + len(profile.certifications)
        + len(profile.languages)
    )


def is_better_profile(new: CVProfile, old: CVProfile) -> bool:
    """A re-read CV replaces the saved one only when it fills a missing
    section, or keeps the same sections with more content."""
    new_missing = len(assess_completeness(new).missing_sections)
    old_missing = len(assess_completeness(old).missing_sections)
    if new_missing != old_missing:
        return new_missing < old_missing
    return _profile_size(new) > _profile_size(old)


def describe_completeness(completeness: CVCompleteness) -> str:
    counts = (
        f"{completeness.skills} kỹ năng, {completeness.work_experiences} kinh nghiệm, "
        f"{completeness.projects} dự án, {completeness.educations} học vấn"
    )
    if completeness.missing_sections:
        missing = ", ".join(
            CV_SECTION_GAP_LABELS[gap] for gap in completeness.missing_sections
        )
        return f"CV có {counts}; còn thiếu: {missing}."
    return f"CV có {counts}; đủ các phần cần cho so khớp."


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
    analysis: RequestAnalysis, request: str, previous: Sequence[JobPosting]
) -> list[JobPosting]:
    """Jobs the user named: a pasted job description or earlier jobs."""
    targets: list[JobPosting] = []
    if analysis.jd_in_message and request.strip():
        targets.append(JobPosting.from_text(request, title=analysis.target_role))
    for ref in analysis.job_refs:
        index = int(ref[1:]) - 1
        if 0 <= index < len(previous):
            targets.append(previous[index].model_copy(update={"origin": "previous"}))
    unique: dict[str, JobPosting] = {}
    for job in targets:
        unique.setdefault(job.job_id, job)
    return list(unique.values())


def market_notes(parsed_jobs: Sequence[ParsedJob], role: str | None) -> list[str]:
    """What the found job posts ask for, for the Career Advisor."""
    usable = [job for job in parsed_jobs if job.quality.is_sufficient] or list(
        parsed_jobs
    )
    if not usable:
        return []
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
    return notes


def _work_order(
    messages: Sequence[PipelineMessage], agent: PipelineAgent
) -> PipelineMessage | None:
    """The latest task or feedback that set ``agent`` to work."""
    return latest_message(
        messages, receiver=agent, kinds=(MessageKind.TASK, MessageKind.FEEDBACK)
    )


def _feedback(order: PipelineMessage | None) -> PipelineMessage | None:
    return order if order is not None and order.kind == MessageKind.FEEDBACK else None


def _ensure_cv_profile(state: RecommendationState) -> CVProfile:
    profile = state.get("cv_profile")
    if profile is None:
        raise ValueError("The CV Parser Agent must run before this agent.")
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
        cv_repository: CVRepository,
        profiler: CandidateProfilerAgent,
        job_search_service: JobSearchExecutor,
        matching_service: JobMatcher,
        reviewer: ReviewerAgent,
        final_agent: FinalRecommendationAgent,
        orchestrator: OrchestratorAgent | None = None,
        jd_parser: JDParserAgent | None = None,
        job_search_agent: JobSearchAgent | None = None,
        cv_reparser: CVReparser | None = None,
        cv_analyzer: CVAnalyzer | None = None,
        career_advisor: CareerAdvisor | None = None,
        cover_letter_writer: CoverLetterGenerator | None = None,
        max_matches: int = 5,
        min_usable_jds: int = 3,
        max_revisions: int = 1,
        search_page_size: int = 10,
        matching_timeout_seconds: float = 180.0,
    ) -> None:
        self._cv_repository = cv_repository
        self._profiler = profiler
        self._job_search_service = job_search_service
        self._matching_service = matching_service
        self._reviewer = reviewer
        self._final_agent = final_agent
        self._orchestrator = orchestrator or OrchestratorAgent()
        self._jd_parser = jd_parser or JDParserAgent()
        self._job_search_agent = job_search_agent
        self._cv_reparser = cv_reparser
        self._cv_analyzer = cv_analyzer
        self._career_advisor = career_advisor
        self._cover_letter_writer = cover_letter_writer
        self._max_matches = max_matches
        self._min_usable_jds = min_usable_jds
        self._max_revisions = max_revisions
        self._search_page_size = search_page_size
        self._matching_timeout_seconds = matching_timeout_seconds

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
                completed_steps=[],
            )
            completed: list[PipelineAgent] = []
        else:
            completed = list(state.get("completed_steps") or [])

        steps_taken = state.get("steps_taken", 0)
        decision = self._orchestrator.decide(
            plan=plan, completed=completed, steps_taken=steps_taken
        )
        outbox.post(
            sender=PipelineAgent.ORCHESTRATOR,
            receiver=decision.agent,
            kind=MessageKind.TASK,
            content=decision.task,
            data={"reason": decision.reason},
        )
        return {
            **update,
            **outbox.update(),
            "next_agent": decision.agent,
            "steps_taken": steps_taken + 1,
        }

    async def _plan(
        self, state: RecommendationState, outbox: PipelineOutbox
    ) -> tuple[RequestAnalysis, list[PipelineAgent], list[JobPosting]]:
        request = (state.get("request") or "").strip()
        has_cv = bool(state.get("cv_id"))
        previous = list(state.get("previous_jobs") or [])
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
            )
        )
        targets = resolve_target_jobs(analysis, request, previous)
        goals, missing = runnable_goals(
            analysis.goals,
            has_cv=has_cv,
            has_target_job=bool(targets),
            has_topic=bool(analysis.search_query or analysis.target_role),
        )
        analysis = analysis.model_copy(update={"missing_inputs": missing})
        plan = plan_steps(goals, has_cv=has_cv)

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
                "source": analysis.source,
            },
        )
        return analysis, plan, targets

    # ------------------------------------------------------------------
    # CV Parser Agent
    # ------------------------------------------------------------------
    async def parse_cv(self, state: RecommendationState) -> dict[str, Any]:
        cv_id = state.get("cv_id")
        if not cv_id:
            raise ValueError("The CV Parser Agent needs an attached CV.")
        outbox = PipelineOutbox(state)
        order = _work_order(outbox.messages, PipelineAgent.CV_PARSER)
        feedback = _feedback(order)

        profile = state.get("cv_profile")
        source = "state"
        if profile is None:
            # The upload task already ran the CV Parser on the file.
            profile = await self._cv_repository.get(cv_id)
            source = "upload"
        if profile is None and self._cv_reparser is not None:
            profile = await self._cv_reparser.reparse(cv_id, feedback=None)
            source = "file"
        if profile is None:
            raise ResourceNotFoundException(resource="CV profile", identifier=cv_id)

        reparsed = False
        improved = False
        if feedback is not None and self._cv_reparser is not None:
            reparsed = True
            try:
                candidate = await self._cv_reparser.reparse(
                    cv_id, feedback=feedback.content
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "CV re-parse after review failed",
                    extra={"cv_id": cv_id, "error_type": type(exc).__name__},
                )
                candidate = None
            if candidate is not None and is_better_profile(candidate, profile):
                profile = candidate
                improved = True
                await self._cv_repository.save(cv_id, profile)

        completeness = assess_completeness(profile)
        summary = describe_completeness(completeness)
        if feedback is not None:
            if improved:
                content = f"Đã đọc lại CV theo phản hồi của Reviewer. {summary}"
                status = ReportStatus.OK
            else:
                content = (
                    "Đã đọc lại CV theo phản hồi của Reviewer nhưng file gốc không "
                    f"có thêm thông tin. {summary}"
                    if reparsed
                    else f"Không thể đọc lại file CV gốc. {summary}"
                )
                status = ReportStatus.NO_RESULTS
        else:
            content = summary
            status = (
                ReportStatus.OK
                if completeness.is_sufficient
                else ReportStatus.LOW_QUALITY
            )

        outbox.post(
            sender=PipelineAgent.CV_PARSER,
            receiver=PipelineAgent.ORCHESTRATOR,
            kind=MessageKind.RESULT,
            content=content,
            status=status,
            reply_to=order.seq if order else None,
            data={
                "source": source,
                "reparsed": reparsed,
                "improved": improved,
                "missing_sections": [
                    gap.value for gap in completeness.missing_sections
                ],
                "skills": completeness.skills,
                "work_experiences": completeness.work_experiences,
                "projects": completeness.projects,
                "educations": completeness.educations,
            },
        )

        if feedback is not None and not improved:
            # An unchanged CV leaves every result valid: only the Reviewer
            # has to look again.
            completed = [
                step
                for step in state.get("plan") or []
                if step != PipelineAgent.REVIEWER
            ]
        else:
            completed = mark_done(state.get("completed_steps"), PipelineAgent.CV_PARSER)
        return {
            **outbox.update(),
            "cv_profile": profile,
            "cv_completeness": completeness,
            "completed_steps": completed,
        }

    # ------------------------------------------------------------------
    # Candidate Profiler Agent
    # ------------------------------------------------------------------
    async def profile_candidate(self, state: RecommendationState) -> dict[str, Any]:
        cv_profile = _ensure_cv_profile(state)
        outbox = PipelineOutbox(state)
        order = _work_order(outbox.messages, PipelineAgent.CANDIDATE_PROFILER)

        candidate = await self._profiler.profile(cv_profile)

        experience = (
            f"{candidate.years_of_experience:g} năm kinh nghiệm"
            if candidate.years_of_experience
            else "chưa có kinh nghiệm chính thức"
        )
        outbox.post(
            sender=PipelineAgent.CANDIDATE_PROFILER,
            receiver=PipelineAgent.ORCHESTRATOR,
            kind=MessageKind.RESULT,
            content=(
                f"{candidate.headline}. Vị trí phù hợp: "
                f"{', '.join(candidate.target_roles)}; cấp độ "
                f"{candidate.seniority.value}, {experience}. Truy vấn tìm việc: "
                f"{'; '.join(candidate.search_queries)}."
            ),
            status=ReportStatus.OK,
            reply_to=order.seq if order else None,
            data={
                "source": candidate.source,
                "target_roles": candidate.target_roles,
                "seniority": candidate.seniority.value,
                "search_queries": candidate.search_queries,
                "core_skills": candidate.core_skills,
            },
        )
        return {
            **outbox.update(),
            "candidate_profile": candidate,
            "completed_steps": mark_done(
                state.get("completed_steps"), PipelineAgent.CANDIDATE_PROFILER
            ),
        }

    # ------------------------------------------------------------------
    # Job Search Agent
    # ------------------------------------------------------------------
    async def search_jobs(self, state: RecommendationState) -> dict[str, Any]:
        cv_profile = state.get("cv_profile")
        candidate = state.get("candidate_profile") or (
            CandidateProfilerAgent.rule_profile(cv_profile) if cv_profile else None
        )
        analysis = state.get("analysis")
        outbox = PipelineOutbox(state)
        order = _work_order(outbox.messages, PipelineAgent.JOB_SEARCH)
        feedback = _feedback(order)

        rounds = list(state.get("search_rounds") or [])
        found_before = list(state.get("found_jobs") or [])
        # Jobs the user named stay; a regular pass (first run, or after the
        # CV changed) replaces the searched ones, a feedback round adds to them.
        named = [item for item in found_before if item.job.origin != "search"]
        previous = found_before if feedback else named
        seen_ids = {item.job.job_id for item in previous}
        if feedback:
            seen_ids |= {item.job.job_id for item in state.get("parsed_jobs") or []}
        round_number = len(rounds) + 1
        query = self._choose_query(
            candidate, analysis, rounds, feedback, state.get("request") or ""
        )
        request = JobSearchRequest(
            query=query,
            filters=JobSearchFilters(),
            page=1,
            page_size=self._search_page_size,
        )
        context = build_job_search_context(cv_profile) if cv_profile else None

        attempts = 1
        error: str | None = None
        result: JobSearchResult | None = None
        try:
            if self._job_search_agent is not None:
                outcome = await self._job_search_agent.run(
                    request,
                    context=context,
                    feedback=feedback.content if feedback else None,
                )
                result = outcome.result
                attempts = max(1, len(outcome.trace.attempts))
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
                feedback=feedback.content if feedback else None,
            )
        )

        if error is not None:
            content = f"Tìm kiếm với truy vấn '{query}' bị lỗi ({error})."
            status = ReportStatus.FAILED
        else:
            content = (
                f"Vòng tìm kiếm {round_number}, truy vấn '{query}': "
                f"{len(hits)} việc, {len(new_jobs)} việc mới"
                + (f" sau {attempts} lần tìm." if attempts > 1 else ".")
            )
            status = ReportStatus.OK if new_jobs else ReportStatus.NO_RESULTS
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
                "titles": [item.job.title for item in new_jobs[:5]],
            },
        )

        update: dict[str, Any] = {
            **outbox.update(),
            "search_rounds": rounds,
            "found_jobs": found,
            "completed_steps": mark_done(
                state.get("completed_steps"), PipelineAgent.JOB_SEARCH
            ),
        }
        if not feedback:
            kept = {item.job.job_id for item in named}
            update["parsed_jobs"] = [
                item
                for item in state.get("parsed_jobs") or []
                if item.job.job_id in kept
            ]
            update["match_outcomes"] = [
                item
                for item in state.get("match_outcomes") or []
                if item.job_id in kept
            ]
        return update

    @staticmethod
    def _choose_query(
        candidate: CandidateProfile | None,
        analysis: RequestAnalysis | None,
        rounds: Sequence[SearchRound],
        feedback: PipelineMessage | None,
        request: str,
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
            [*candidate.search_queries, *candidate.target_roles] if candidate else []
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
    # JD Parser Agent
    # ------------------------------------------------------------------
    async def parse_job_descriptions(
        self, state: RecommendationState
    ) -> dict[str, Any]:
        outbox = PipelineOutbox(state)
        order = _work_order(outbox.messages, PipelineAgent.JD_PARSER)
        parsed = list(state.get("parsed_jobs") or [])
        done = {item.job.job_id for item in parsed}
        new = [
            item
            for item in state.get("found_jobs") or []
            if item.job.job_id not in done
        ]

        new_parsed = self._jd_parser.parse_many(new)
        parsed.extend(new_parsed)
        usable = sum(item.quality.is_sufficient for item in parsed)
        new_usable = sum(item.quality.is_sufficient for item in new_parsed)
        insufficient = [item for item in new_parsed if not item.quality.is_sufficient]
        searched = [item for item in parsed if item.job.origin == "search"]

        content = (
            f"Phân tích {len(new_parsed)} JD mới: {new_usable} đủ dữ liệu, "
            f"{len(insufficient)} thiếu dữ liệu. Tổng cộng {usable}/{len(parsed)} JD "
            "dùng được để so khớp."
        )
        enough = (
            not searched
            or sum(item.quality.is_sufficient for item in searched)
            >= self._min_usable_jds
        )
        outbox.post(
            sender=PipelineAgent.JD_PARSER,
            receiver=PipelineAgent.ORCHESTRATOR,
            kind=MessageKind.RESULT,
            content=content,
            status=(
                ReportStatus.NO_RESULTS
                if not parsed
                else ReportStatus.OK
                if enough
                else ReportStatus.LOW_QUALITY
            ),
            reply_to=order.seq if order else None,
            data={
                "parsed": len(new_parsed),
                "usable": usable,
                "total": len(parsed),
                "requirements": sum(len(item.requirements) for item in new_parsed),
                "insufficient": [
                    {"title": item.job.title, "issues": item.quality.issues}
                    for item in insufficient[:5]
                ],
            },
        )
        return {
            **outbox.update(),
            "parsed_jobs": parsed,
            "completed_steps": mark_done(
                state.get("completed_steps"), PipelineAgent.JD_PARSER
            ),
        }

    # ------------------------------------------------------------------
    # Matching Agent
    # ------------------------------------------------------------------
    async def match_jobs(self, state: RecommendationState) -> dict[str, Any]:
        cv_profile = _ensure_cv_profile(state)
        outbox = PipelineOutbox(state)
        order = _work_order(outbox.messages, PipelineAgent.MATCHING)
        feedback = _feedback(order)

        outcomes = {item.job_id: item for item in state.get("match_outcomes") or []}
        parsed = {item.job.job_id: item for item in state.get("parsed_jobs") or []}

        if feedback is not None:
            targets = [
                parsed[job_id]
                for job_id in dict.fromkeys(feedback.data.get("job_ids") or [])
                if job_id in parsed
            ]
            note = feedback.content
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
            note = None

        results = await self._run_matches(cv_profile, targets, feedback=note)
        for outcome in results:
            previous = outcomes.get(outcome.job_id)
            if previous is not None and feedback is not None:
                outcome = outcome.model_copy(update={"attempt": previous.attempt + 1})
            outcomes[outcome.job_id] = outcome

        succeeded = [
            item for item in results if item.status == MatchOutcomeStatus.SUCCESS
        ]
        failed = len(results) - len(succeeded)
        best = max(
            (item for item in outcomes.values() if item.match is not None),
            key=lambda item: item.match.overall_score,  # type: ignore[union-attr]
            default=None,
        )
        best_text = ""
        if best is not None and best.match is not None and best.job_id in parsed:
            job = parsed[best.job_id].job
            where = f" tại {job.company}" if job.company else ""
            score = best.match.overall_score
            best_text = f" Phù hợp nhất: {job.title}{where} ({score:.0f}/100)."
        prefix = (
            "So khớp lại theo phản hồi của Reviewer: " if feedback is not None else ""
        )
        content = (
            f"{prefix}{len(results)} việc được so khớp, {len(succeeded)} thành công, "
            f"{failed} lỗi.{best_text}"
            if results
            else "Không có JD đủ dữ liệu để so khớp."
        )
        outbox.post(
            sender=PipelineAgent.MATCHING,
            receiver=PipelineAgent.ORCHESTRATOR,
            kind=MessageKind.RESULT,
            content=content,
            status=(
                ReportStatus.NO_RESULTS
                if not results
                else ReportStatus.OK
                if not failed
                else ReportStatus.LOW_QUALITY
                if succeeded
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
                    for item in succeeded
                    if item.match is not None and item.job_id in parsed
                ],
            },
        )
        return {
            **outbox.update(),
            "match_outcomes": list(outcomes.values()),
            "completed_steps": mark_done(
                state.get("completed_steps"), PipelineAgent.MATCHING
            ),
        }

    async def _run_matches(
        self,
        cv_profile: CVProfile,
        targets: Sequence[ParsedJob],
        *,
        feedback: str | None,
    ) -> list[JobMatchOutcome]:
        if not targets:
            return []

        async def match_one(parsed: ParsedJob) -> JobMatchingResult:
            matching_input = JobMatchingInput(
                cv_profile=cv_profile, job=parsed.job.to_match_target()
            )
            if feedback:
                return await self._matching_service.match(  # type: ignore[call-arg]
                    matching_input, feedback=feedback
                )
            return await self._matching_service.match(matching_input)

        tasks = {asyncio.create_task(match_one(item)): item for item in targets}
        done, pending = await asyncio.wait(
            tasks, timeout=self._matching_timeout_seconds
        )
        outcomes: list[JobMatchOutcome] = []
        for task, parsed in tasks.items():
            job_id = parsed.job.job_id
            if task in pending:
                task.cancel()
                outcomes.append(
                    JobMatchOutcome(
                        job_id=job_id,
                        status=MatchOutcomeStatus.SKIPPED,
                        error_code="MATCHING_TIMEOUT",
                        reviewer_feedback=feedback,
                    )
                )
                continue
            try:
                result = task.result()
            except Exception as exc:
                logger.warning(
                    "A job could not be matched",
                    extra={"error_type": type(exc).__name__},
                )
                outcomes.append(
                    JobMatchOutcome(
                        job_id=job_id,
                        status=MatchOutcomeStatus.FAILED,
                        error_code=_error_code(exc),
                        reviewer_feedback=feedback,
                    )
                )
                continue
            outcomes.append(
                JobMatchOutcome(
                    job_id=job_id,
                    status=MatchOutcomeStatus.SUCCESS,
                    match=result,
                    reviewer_feedback=feedback,
                )
            )
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        return outcomes

    # ------------------------------------------------------------------
    # CV Analyst Agent
    # ------------------------------------------------------------------
    async def analyze_cv(self, state: RecommendationState) -> dict[str, Any]:
        cv_profile = _ensure_cv_profile(state)
        outbox = PipelineOutbox(state)
        order = _work_order(outbox.messages, PipelineAgent.CV_ANALYST)
        errors = dict(state.get("agent_errors") or {})
        review: CVAnalysisResult | None = None

        if self._cv_analyzer is None:
            errors[PipelineAgent.CV_ANALYST.value] = "NOT_CONFIGURED"
        else:
            try:
                review = await self._cv_analyzer.analyze(
                    CVAnalysisInput(
                        cv_profile=cv_profile,
                        user_request=self._request_text(state, "Nhận xét CV của tôi."),
                    )
                )
                errors.pop(PipelineAgent.CV_ANALYST.value, None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                errors[PipelineAgent.CV_ANALYST.value] = _error_code(exc)
                logger.warning(
                    "CV analysis failed in the assistant workflow",
                    extra={"error_type": type(exc).__name__},
                )

        if review is not None:
            content = (
                f"CV đạt {review.overall_score:.0f}/100 "
                f"({review.quality_level.value}): {len(review.strengths)} điểm mạnh, "
                f"{len(review.weaknesses)} điểm yếu, "
                f"{len(review.improvements)} đề xuất chỉnh sửa."
            )
            status = ReportStatus.OK
        else:
            content = "Không đánh giá được CV lần này."
            status = ReportStatus.FAILED
        outbox.post(
            sender=PipelineAgent.CV_ANALYST,
            receiver=PipelineAgent.ORCHESTRATOR,
            kind=MessageKind.RESULT,
            content=content,
            status=status,
            reply_to=order.seq if order else None,
            data={
                "overall_score": review.overall_score if review else None,
                "error": errors.get(PipelineAgent.CV_ANALYST.value),
            },
        )
        return {
            **outbox.update(),
            "cv_review": review,
            "agent_errors": errors,
            "completed_steps": mark_done(
                state.get("completed_steps"), PipelineAgent.CV_ANALYST
            ),
        }

    # ------------------------------------------------------------------
    # Career Advisor Agent
    # ------------------------------------------------------------------
    async def advise_career(self, state: RecommendationState) -> dict[str, Any]:
        outbox = PipelineOutbox(state)
        order = _work_order(outbox.messages, PipelineAgent.CAREER_ADVISOR)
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
        notes = market_notes(
            state.get("parsed_jobs") or [],
            analysis.target_role if analysis else None,
        )
        plan: CareerAdviceResult | None = None

        if self._career_advisor is None:
            errors[PipelineAgent.CAREER_ADVISOR.value] = "NOT_CONFIGURED"
        else:
            try:
                plan = await self._career_advisor.advise(
                    CareerAdviceInput(
                        user_request=self._request_text(
                            state, "Tôi nên học gì để phát triển sự nghiệp?"
                        ),
                        cv_profile=state.get("cv_profile"),
                        matching_results=matches[:3],
                        agent_notes=notes[:10],
                    )
                )
                errors.pop(PipelineAgent.CAREER_ADVISOR.value, None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                errors[PipelineAgent.CAREER_ADVISOR.value] = _error_code(exc)
                logger.warning(
                    "Career advice failed in the assistant workflow",
                    extra={"error_type": type(exc).__name__},
                )

        if plan is not None:
            content = (
                f"Lộ trình {len(plan.roadmap)} giai đoạn, "
                f"{len(plan.skill_gaps)} kỹ năng "
                f"cần bổ sung, {len(plan.recommended_roles)} vị trí gợi ý."
            )
            status = ReportStatus.OK
        else:
            content = "Không lập được lộ trình nghề nghiệp lần này."
            status = ReportStatus.FAILED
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
                "error": errors.get(PipelineAgent.CAREER_ADVISOR.value),
            },
        )
        return {
            **outbox.update(),
            "career_plan": plan,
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
        order = _work_order(outbox.messages, PipelineAgent.COVER_LETTER_WRITER)
        feedback = _feedback(order)
        errors = dict(state.get("agent_errors") or {})
        targets = list(state.get("target_jobs") or [])
        letter: CoverLetterResult | None = None
        job = targets[0] if targets else None

        request = self._request_text(state, "Viết thư ứng tuyển cho công việc này.")
        if feedback is not None:
            request = (
                f"{request}\n\nYêu cầu chỉnh sửa từ Reviewer: {feedback.content}"
            )[:2_000]

        if job is None:
            errors[PipelineAgent.COVER_LETTER_WRITER.value] = "NO_TARGET_JOB"
        elif self._cover_letter_writer is None:
            errors[PipelineAgent.COVER_LETTER_WRITER.value] = "NOT_CONFIGURED"
        else:
            try:
                letter = await self._cover_letter_writer.generate(
                    CoverLetterInput(
                        user_request=request[:2_000],
                        cv_profile=cv_profile,
                        job=job.to_match_target(),
                    )
                )
                errors.pop(PipelineAgent.COVER_LETTER_WRITER.value, None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                errors[PipelineAgent.COVER_LETTER_WRITER.value] = _error_code(exc)
                logger.warning(
                    "Cover letter failed in the assistant workflow",
                    extra={"error_type": type(exc).__name__},
                )

        if letter is not None:
            content = (
                f"Đã viết thư ứng tuyển cho {job.title if job else 'công việc'} "
                f"({letter.word_count} từ)"
                + (
                    f"; còn {len(letter.grounding_warnings)} cảnh báo bám CV."
                    if letter.grounding_warnings
                    else "."
                )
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
                "error": errors.get(PipelineAgent.COVER_LETTER_WRITER.value),
            },
        )
        return {
            **outbox.update(),
            "cover_letter": letter,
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
    async def review(self, state: RecommendationState) -> dict[str, Any]:
        outbox = PipelineOutbox(state)
        order = _work_order(outbox.messages, PipelineAgent.REVIEWER)
        reviews = list(state.get("reviews") or [])
        counts = dict(state.get("revision_counts") or {})
        cv_profile = state.get("cv_profile")
        completeness = state.get("cv_completeness") or (
            assess_completeness(cv_profile) if cv_profile else None
        )

        view = ReviewerView(
            round=len(reviews) + 1,
            completeness=completeness,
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
            request=(state.get("analysis").summary if state.get("analysis") else ""),
            cover_letter=state.get("cover_letter"),
            agent_errors=state.get("agent_errors") or {},
        )
        decision = await self._reviewer.review(view)
        reviews.append(decision)
        issues = [
            {"target": issue.target.value, "code": issue.code, "message": issue.message}
            for issue in decision.issues
        ]

        if decision.approved or decision.target is None:
            outbox.post(
                sender=PipelineAgent.REVIEWER,
                receiver=PipelineAgent.ORCHESTRATOR,
                kind=MessageKind.RESULT,
                content=f"Chất lượng đạt yêu cầu. {decision.reason}",
                status=ReportStatus.OK,
                reply_to=order.seq if order else None,
                data={
                    "round": decision.round,
                    "approved": True,
                    "source": decision.source.value,
                    "issues": issues,
                },
            )
            return {
                **outbox.update(),
                "reviews": reviews,
                "next_agent": PipelineAgent.FINAL_RECOMMENDATION,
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
                "round": decision.round,
                "approved": False,
                "source": decision.source.value,
                "issues": issues,
                "job_ids": decision.job_ids,
                "search_query": decision.search_query,
            },
        )
        return {
            **outbox.update(),
            "reviews": reviews,
            "revision_counts": counts,
            "next_agent": target,
            # The target and everything that depends on it must run again.
            "completed_steps": mark_stale(state.get("completed_steps"), target),
        }

    # ------------------------------------------------------------------
    # Final Recommendation Agent
    # ------------------------------------------------------------------
    async def recommend(self, state: RecommendationState) -> dict[str, Any]:
        outbox = PipelineOutbox(state)
        cv_profile = state.get("cv_profile")
        candidate = state.get("candidate_profile")
        if candidate is None and cv_profile is not None:
            candidate = CandidateProfilerAgent.rule_profile(cv_profile)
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
        result = await self._final_agent.recommend(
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
            agent_errors=state.get("agent_errors") or {},
        )
        outbox.post(
            sender=PipelineAgent.FINAL_RECOMMENDATION,
            receiver=PipelineAgent.USER,
            kind=MessageKind.FINAL,
            content=result.headline,
            status=ReportStatus.OK,
            data={
                "recommended_jobs": len(result.recommended_jobs),
                "job_listings": len(result.job_listings),
                "generated_by": result.generated_by,
            },
        )
        return {
            **outbox.update(),
            "final_recommendation": result,
            "next_agent": None,
        }

"""CV Agent: everything the system knows about the candidate's CV.

Goal: give the other agents a CV profile they can rely on, and answer their
questions about the CV with evidence quoted from it.

Its turn on a task (from the Orchestrator or the Reviewer):
    observe the saved profile (which sections are missing)
    -> decide: RereadCV(focus) | AcceptProfile        (LLM when both apply)
    -> tools as the plan needs: CandidateProfiler (roles, level, search
       queries), CVQualityAssessor (the CV review the user asked for).

Its turn on a question (``query`` from the Matching Agent or the Cover
Letter Writer, or a user's critique):
    SearchCV(terms) -> observe the excerpts found
    -> SearchCV(other wording) | RereadCV(focus) | AnswerQuestion(...)
The LLM only sees an outline of the CV (skills, job titles, project names),
so it has to search to find evidence, and an answer may only cite excerpts
a search actually returned. A skill found in the CV text but missing from
the skill list is added to the profile.
"""

import asyncio
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Protocol

from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import BaseModel, Field

from app.agents.base import ActionRejected, LoopOutcome, ToolSpec, run_tool_loop
from app.prompts.cv_agent import (
    CV_ANSWER_SYSTEM_PROMPT,
    CV_ANSWER_TASK_TEMPLATE,
    CV_WORK_SYSTEM_PROMPT,
    CV_WORK_TASK_TEMPLATE,
)
from app.repositories.cv import CVRepository
from app.schemas.agent_protocol import DecisionSource
from app.schemas.cv_analysis import CVAnalysisInput, CVAnalysisResult
from app.schemas.cv_profile import CVProfile
from app.schemas.recommendation import (
    CV_SECTION_GAP_LABELS,
    CandidateProfile,
    CritiqueAspect,
    CritiqueResponse,
    CritiqueVerdict,
    CVCompleteness,
    CVEvidenceAnswer,
    CVSectionGap,
    PipelineAgent,
)
from app.tools.candidate_profiler import CandidateProfiler
from app.tools.cv_search import has_skill, search_cv

logger = logging.getLogger(__name__)

SCORE_CHANGE = 3.0


class CVReparser(Protocol):
    async def reparse(
        self, cv_id: str, *, feedback: str | None
    ) -> CVProfile | None: ...


class CVAnalyzer(Protocol):
    async def analyze(self, analysis_input: CVAnalysisInput) -> CVAnalysisResult: ...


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


def cv_outline(profile: CVProfile) -> str:
    """What the CV Agent's LLM sees of the CV before it searches."""
    jobs = [
        " - ".join(part for part in (job.job_title, job.company) if part)
        for job in profile.work_experiences
    ]
    projects = [project.name for project in profile.projects if project.name]
    return json.dumps(
        {
            "skills": profile.skills[:40],
            "work_experiences": [job for job in jobs if job][:8],
            "projects": projects[:8],
            "educations": [
                education.field_of_study or education.degree
                for education in profile.educations
                if education.field_of_study or education.degree
            ][:3],
            "certifications": [
                item.name for item in profile.certifications if item.name
            ][:5],
        },
        ensure_ascii=False,
    )


def _excerpt_text(hit: str) -> str:
    return hit.split(": ", 1)[1] if ": " in hit else hit


# --------------------------------------------------------------------------
# Tools of the CV Agent's LLM (class name = tool name)
# --------------------------------------------------------------------------
class RereadCV(BaseModel):
    """Read the original CV file again, focusing on what is missing. Slow:
    use it only when the saved profile lacks something the file may hold."""

    focus: str = Field(
        min_length=1,
        max_length=400,
        description="Vietnamese: which information to look for in the file.",
    )


class AcceptProfile(BaseModel):
    """Keep the saved profile: it is complete enough, or reading the file
    again would not add anything."""

    reason: str = Field(min_length=1, max_length=300)


class SearchCV(BaseModel):
    """Search the CV text (every section) for terms. Returns the excerpts
    that mention them. Try synonyms, abbreviations or Vietnamese wording
    when a term finds nothing."""

    terms: list[str] = Field(min_length=1, max_length=6)


class AnswerQuestion(BaseModel):
    """Answer the question and end your turn."""

    found: bool = Field(description="True only if a search returned evidence.")
    evidence: list[str] = Field(
        default_factory=list,
        max_length=4,
        description="Excerpts copied from the search results that prove it.",
    )
    answer: str = Field(
        min_length=1,
        max_length=600,
        description="Vietnamese answer for the agent that asked.",
    )
    add_skill: str | None = Field(
        default=None,
        max_length=80,
        description=(
            "A skill the evidence proves but the CV's skill list lacks; it "
            "will be added to the profile. Null otherwise."
        ),
    )


# --------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------
@dataclass
class CVWorkResult:
    profile: CVProfile
    completeness: CVCompleteness
    loaded_from: str
    candidate: CandidateProfile | None = None
    review: CVAnalysisResult | None = None
    review_error: str | None = None
    reread: bool = False
    improved: bool = False
    critique: CritiqueResponse | None = None
    outcome: LoopOutcome | None = None


@dataclass
class CVQueryResult:
    answer: CVEvidenceAnswer
    profile: CVProfile
    outcome: LoopOutcome
    searches: list[list[str]] = field(default_factory=list)


@dataclass
class _QueryState:
    profile: CVProfile
    hits: list[str] = field(default_factory=list)
    searches: list[list[str]] = field(default_factory=list)
    reread: bool = False


# --------------------------------------------------------------------------
# Agent
# --------------------------------------------------------------------------
class CVAgent:
    def __init__(
        self,
        *,
        cv_repository: CVRepository,
        profiler: CandidateProfiler,
        llm: BaseChatModel | None = None,
        analyzer: CVAnalyzer | None = None,
        reparser: CVReparser | None = None,
        timeout_seconds: float = 60.0,
        max_query_steps: int = 4,
    ) -> None:
        self._cv_repository = cv_repository
        self._profiler = profiler
        self._llm = llm
        self._analyzer = analyzer
        self._reparser = reparser
        self._timeout_seconds = timeout_seconds
        self._max_query_steps = max_query_steps

    # ------------------------------------------------------------------
    # Task: prepare the CV for the plan
    # ------------------------------------------------------------------
    async def load(self, cv_id: str, current: CVProfile | None) -> tuple[CVProfile, str]:
        if current is not None:
            return current, "state" # Có sẵn trong state thì dùng
        profile = await self._cv_repository.get(cv_id)
        if profile is not None:
            return profile, "upload" # Đọc trong DB
        if self._reparser is not None:
            profile = await self._reparser.reparse(cv_id, feedback=None) 
            if profile is not None:
                return profile, "file" # Parse lại file gốc
        from app.core.exceptions import ResourceNotFoundException

        raise ResourceNotFoundException(resource="CV profile", identifier=cv_id)

    async def work(
        self,
        *,
        cv_id: str,
        profile: CVProfile | None,
        feedback: str | None = None,
        needs_candidate: bool = False,
        candidate: CandidateProfile | None = None,
        needs_review: bool = False,
        request: str = "",
        critique: str | None = None,
        claimed_skills: Sequence[str] = (),
        previous_review: CVAnalysisResult | None = None,
    ) -> CVWorkResult:
        profile, loaded_from = await self.load(cv_id, profile)
        result = CVWorkResult(
            profile=profile,
            completeness=assess_completeness(profile),
            loaded_from=loaded_from,
        )

        async def reread(action: RereadCV) -> str:
            if result.reread:
                raise ActionRejected("the file was already read again this turn")
            result.reread = True
            candidate_profile = await self._safe_reparse(cv_id, action.focus)
            if candidate_profile is not None and is_better_profile(
                candidate_profile, result.profile
            ):
                result.profile = candidate_profile
                result.improved = True
                await self._cv_repository.save(cv_id, candidate_profile)
            result.completeness = assess_completeness(result.profile)
            summary = describe_completeness(result.completeness)
            if result.improved:
                return f"Đã đọc lại file và bổ sung thông tin. {summary}"
            return f"Đã đọc lại file nhưng không có thêm thông tin. {summary}"

        def tools() -> list[ToolSpec]:
            specs = [ToolSpec(AcceptProfile)]
            if (
                self._reparser is not None
                and not result.reread
                and (feedback or result.completeness.missing_sections)
            ):
                specs.insert(0, ToolSpec(RereadCV, reread))
            return specs

        def policy(available, steps):
            names = {spec.name for spec in available}
            # Read the file again when the Reviewer asks for it; otherwise
            # trust the profile parsed at upload.
            if feedback and "RereadCV" in names:
                return "RereadCV", RereadCV(focus=feedback[:400])
            return "AcceptProfile", AcceptProfile(reason="Dùng hồ sơ CV đã lưu.")

        result.outcome = await run_tool_loop(
            llm=self._llm,
            system_prompt=CV_WORK_SYSTEM_PROMPT,
            task=CV_WORK_TASK_TEMPLATE.format(
                completeness=describe_completeness(result.completeness),
                feedback=feedback or "(none)",
                request=request[:500] or "(none)",
            ),
            tools=tools,
            policy=policy,
            max_steps=2,
            timeout_seconds=self._timeout_seconds,
            agent_name=PipelineAgent.CV.value,
        )

        if needs_candidate and (candidate is None or result.improved):
            result.candidate = await self._profiler.profile(result.profile)
        else:
            result.candidate = candidate

        if needs_review:
            await self._review(result, request=request, critique=critique)
            if critique:
                result.critique = self._review_verdict(
                    result, critique, claimed_skills, previous_review
                )
        return result

    async def _safe_reparse(self, cv_id: str, focus: str) -> CVProfile | None:
        if self._reparser is None:
            return None
        try:
            return await self._reparser.reparse(cv_id, feedback=focus)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "CV re-read failed",
                extra={"cv_id": cv_id, "error_type": type(exc).__name__},
            )
            return None

    async def _review(
        self, result: CVWorkResult, *, request: str, critique: str | None
    ) -> None:
        if self._analyzer is None:
            result.review_error = "NOT_CONFIGURED"
            return
        user_request = request or "Nhận xét CV của tôi."
        if critique:
            user_request = (
                f"{user_request}\n\nNgười dùng phản biện nhận xét trước: {critique}. "
                "Xem xét lại công bằng theo bằng chứng trong CV."
            )
        try:
            result.review = await self._analyzer.analyze(
                CVAnalysisInput(cv_profile=result.profile, user_request=user_request[:2_000])
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            from app.core.exceptions import AppException

            result.review_error = (
                exc.code if isinstance(exc, AppException) else type(exc).__name__
            )[:100]
            logger.warning(
                "CV review failed", extra={"error_type": type(exc).__name__}
            )

    @staticmethod
    def _review_verdict(
        result: CVWorkResult,
        critique: str,
        claimed_skills: Sequence[str],
        previous: CVAnalysisResult | None,
    ) -> CritiqueResponse:
        evidence = search_cv(result.profile, claimed_skills) if claimed_skills else []
        review = result.review
        if review is None:
            return CritiqueResponse(
                agent=PipelineAgent.CV,
                aspect=CritiqueAspect.CV_REVIEW,
                verdict=CritiqueVerdict.REJECTED,
                reply="Lần này mình chưa đánh giá lại được CV, bạn thử gửi lại sau nhé.",
            )
        if previous is not None and review.overall_score >= previous.overall_score + SCORE_CHANGE:
            verdict = CritiqueVerdict.ACCEPTED
            reply = (
                f"Bạn nói đúng: xem lại theo ý kiến của bạn, điểm CV điều chỉnh từ "
                f"{previous.overall_score:.0f} lên {review.overall_score:.0f}/100."
            )
        elif previous is not None:
            weakness = review.weaknesses[0].finding if review.weaknesses else review.summary
            verdict = CritiqueVerdict.REJECTED
            reply = (
                "Mình đã đánh giá lại CV theo ý kiến của bạn nhưng điểm vẫn ở mức "
                f"{review.overall_score:.0f}/100, vì: {weakness}"
            )
        else:
            verdict = CritiqueVerdict.PARTIAL
            reply = (
                "Mình đã đánh giá lại CV có tính đến ý kiến của bạn: "
                f"{review.summary}"
            )
        if claimed_skills and not evidence:
            reply += (
                f" Lưu ý: CV chưa ghi {', '.join(claimed_skills)}, nên nhận xét "
                "không thể tính phần này."
            )
        elif claimed_skills:
            reply += (
                f" CV có ghi {', '.join(claimed_skills)} và lần đánh giá này đã "
                "tính phần đó."
            )
        return CritiqueResponse(
            agent=PipelineAgent.CV,
            aspect=CritiqueAspect.CV_REVIEW,
            verdict=verdict,
            reply=reply[:1_000],
            evidence=[_excerpt_text(hit) for hit in evidence[:3]],
        )

    # ------------------------------------------------------------------
    # Question from another agent
    # ------------------------------------------------------------------
    async def answer(
        self,
        *,
        cv_id: str | None,
        profile: CVProfile,
        question: str,
        terms: Sequence[str],
        asker: PipelineAgent,
        allow_reread: bool = False,
    ) -> CVQueryResult:
        state = _QueryState(profile=profile)
        terms = [term for term in terms if term.strip()][:6] or [question[:80]]

        async def search(action: SearchCV) -> str:
            found = search_cv(state.profile, action.terms)
            state.searches.append(list(action.terms))
            for hit in found:
                if hit not in state.hits:
                    state.hits.append(hit)
            if not found:
                return f"Không có đoạn nào trong CV nhắc tới: {', '.join(action.terms)}."
            return "Tìm thấy:\n" + "\n".join(f"- {hit}" for hit in found)

        async def reread(action: RereadCV) -> str:
            state.reread = True
            new = await self._safe_reparse(cv_id or "", action.focus) if cv_id else None
            if new is None:
                return "Không đọc lại được file CV gốc."
            if search_cv(new, terms) or is_better_profile(new, state.profile):
                state.profile = new
                if cv_id:
                    await self._cv_repository.save(cv_id, new)
                return "Đã đọc lại file CV và cập nhật hồ sơ; hãy tìm lại."
            return "Đã đọc lại file CV nhưng không có thêm thông tin."

        def tools() -> list[ToolSpec]:
            specs = [ToolSpec(SearchCV, search)]
            if allow_reread and cv_id and self._reparser is not None and not state.reread:
                specs.append(ToolSpec(RereadCV, reread))
            if state.searches:
                specs.append(ToolSpec(AnswerQuestion))
            return specs

        def policy(available, steps):
            names = {spec.name for spec in available}
            if not state.searches:
                return "SearchCV", SearchCV(terms=list(terms))
            if not state.hits and "RereadCV" in names:
                return "RereadCV", RereadCV(focus=question[:400])
            if state.reread and len(state.searches) < 2 and "SearchCV" in names:
                return "SearchCV", SearchCV(terms=list(terms))
            return "AnswerQuestion", self._rule_answer(state, terms)

        outcome = await run_tool_loop(
            llm=self._llm,
            system_prompt=CV_ANSWER_SYSTEM_PROMPT,
            task=CV_ANSWER_TASK_TEMPLATE.format(
                asker=asker.value,
                question=question[:600],
                terms=", ".join(terms),
                outline=cv_outline(profile),
            ),
            tools=tools,
            policy=policy,
            max_steps=self._max_query_steps,
            timeout_seconds=self._timeout_seconds,
            agent_name=PipelineAgent.CV.value,
        )
        answer = await self._grounded_answer(state, outcome, cv_id)
        return CVQueryResult(
            answer=answer,
            profile=state.profile,
            outcome=outcome,
            searches=state.searches,
        )

    @staticmethod
    def _rule_answer(state: _QueryState, terms: Sequence[str]) -> AnswerQuestion:
        if state.hits:
            skill = next(
                (term for term in terms if not has_skill(state.profile, term)), None
            )
            return AnswerQuestion(
                found=True,
                evidence=state.hits[:3],
                answer=(
                    f"CV có bằng chứng cho {', '.join(terms)}: "
                    + "; ".join(_excerpt_text(hit) for hit in state.hits[:2])
                )[:600],
                add_skill=skill if len(terms) == 1 else None,
            )
        return AnswerQuestion(
            found=False,
            answer=(
                f"Không tìm thấy {', '.join(terms)} trong CV"
                + (" (kể cả khi đọc lại file gốc)." if state.reread else ".")
            ),
        )

    async def _grounded_answer(
        self, state: _QueryState, outcome: LoopOutcome, cv_id: str | None
    ) -> CVEvidenceAnswer:
        """Only excerpts a search returned may be cited (no invented
        evidence); a skill is added only when the evidence supports it."""
        args: AnswerQuestion = outcome.args
        observed = {hit: _excerpt_text(hit) for hit in state.hits}
        evidence = [
            hit
            for hit in observed
            if any(
                item.strip() and (item.strip() in hit or observed[hit] in item)
                for item in args.evidence
            )
        ]
        found = args.found
        if found and not evidence:
            evidence = state.hits[:2]
            found = bool(evidence)
        answer_text = args.answer if found == args.found else (
            "Không tìm thấy bằng chứng trong CV cho câu hỏi này."
        )

        added: str | None = None
        skill = (args.add_skill or "").strip()
        if found and skill and not has_skill(state.profile, skill) and search_cv(
            state.profile, [skill]
        ):
            state.profile = state.profile.model_copy(
                update={"skills": [*state.profile.skills, skill]}
            )
            added = skill
            if cv_id:
                await self._cv_repository.save(cv_id, state.profile)

        return CVEvidenceAnswer(
            found=found,
            answer=answer_text[:800],
            evidence=[_excerpt_text(hit) for hit in evidence[:4]],
            reread=state.reread,
            added_skill=added,
            source=outcome.source if outcome.steps else DecisionSource.POLICY,
        )

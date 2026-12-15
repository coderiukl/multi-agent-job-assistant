"""Answer composer: the one answer the user receives (a tool of the
Orchestrator Agent, used when it finishes).

It gathers what the planned agents produced (matched jobs, found jobs, a CV
review, a career plan, a cover letter, the agents' answers to the user's
critique) into a single reply to the user's message. Ranking, scores and
requirement counts come from the Matching Agent and are not changed here. The LLM writes the reply around them: the
answer text, a verdict and a next action per matched job, the skill gaps to
close, CV edits and next steps. When the LLM fails, rules fill in the same
structure, so every message ends with a complete answer. A request that
lacks an input (a CV, a job description, a topic) is answered with a
question by rule.
"""

import asyncio
import json
import logging
from collections import Counter
from collections.abc import Sequence
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel

from app.agents.orchestrator_agent import format_history, format_previous_jobs
from app.agents.reviewer_agent import requirement_counts
from app.prompts.final_recommendation import FINAL_RECOMMENDATION_PROMPT
from app.schemas.career_advice import AdvicePriority, CareerAdviceResult
from app.schemas.cover_letter import CoverLetterResult
from app.schemas.cv_analysis import CVAnalysisResult, CVQualityLevel
from app.schemas.job_matching import MatchDimension, MatchStatus
from app.schemas.recommendation import (
    CV_SECTION_GAP_LABELS,
    USER_GOAL_LABELS,
    CandidateProfile,
    ConversationTurn,
    CritiqueResponse,
    CritiqueVerdict,
    CVCompleteness,
    FinalRecommendation,
    FinalRecommendationDraft,
    JobListing,
    JobMatchOutcome,
    JobPosting,
    JobVerdict,
    MatchOutcomeStatus,
    MissingInput,
    ParsedJob,
    PipelineAgent,
    RecommendationStats,
    RecommendedJob,
    RequestAnalysis,
    ReviewDecision,
    ReviewRevision,
    ReviewSummary,
    MarketOutlook,
    SkillDemand,
    SkillGapAdvice,
    UserGoal,
)
from app.tools.market_insights import outlook_note

logger = logging.getLogger(__name__)

VERDICT_LABELS: dict[JobVerdict, str] = {
    JobVerdict.APPLY_NOW: "nên ứng tuyển ngay",
    JobVerdict.APPLY_AFTER_UPSKILLING: "ứng tuyển sau khi bổ sung kỹ năng",
    JobVerdict.STRETCH: "thử thách lớn",
    JobVerdict.NOT_RECOMMENDED: "chưa phù hợp",
}

QUALITY_LABELS: dict[CVQualityLevel, str] = {
    CVQualityLevel.EXCELLENT: "rất tốt",
    CVQualityLevel.GOOD: "tốt",
    CVQualityLevel.NEEDS_IMPROVEMENT: "cần cải thiện",
    CVQualityLevel.WEAK: "còn yếu",
}

MISSING_INPUT_QUESTIONS: dict[MissingInput, str] = {
    MissingInput.CV: "Bạn hãy đính kèm CV (PDF hoặc DOCX) bằng nút kẹp giấy",
    MissingInput.JOB_DESCRIPTION: (
        "dán nội dung JD (mô tả công việc) vào tin nhắn, hoặc nói rõ công việc "
        "nào trong danh sách trước (ví dụ: việc J2)"
    ),
    MissingInput.SEARCH_TOPIC: (
        "cho mình biết vị trí, kỹ năng hoặc lĩnh vực bạn muốn tìm (ví dụ: "
        "Backend Python ở Hà Nội)"
    ),
    MissingInput.PREVIOUS_RESULT: (
        "mình chưa có kết quả nào trong cuộc trò chuyện này để xem lại; bạn "
        "hãy gửi yêu cầu trước (ví dụ: gửi CV để tìm việc phù hợp)"
    ),
    MissingInput.LETTER_REWRITE: (
        "bạn đã duyệt thư ứng tuyển cho việc này ở tin nhắn trước, nên mình "
        'giữ nguyên bản đó. Nếu muốn bản mới thay thế, hãy nhắn "viết lại thư" '
        "kèm điều bạn muốn đổi"
    ),
}

CRITIQUE_VERDICT_LABELS: dict[CritiqueVerdict, str] = {
    CritiqueVerdict.ACCEPTED: "đồng ý",
    CritiqueVerdict.PARTIAL: "đồng ý một phần",
    CritiqueVerdict.REJECTED: "giữ nguyên kết quả",
}

AGENT_LABELS: dict[PipelineAgent, str] = {
    PipelineAgent.ORCHESTRATOR: "Orchestrator",
    PipelineAgent.CV: "CV Agent",
    PipelineAgent.JOB_SEARCH: "Job Search Agent",
    PipelineAgent.MATCHING: "Matching Agent",
    PipelineAgent.CAREER_ADVISOR: "Career Advisor Agent",
    PipelineAgent.COVER_LETTER_WRITER: "Cover Letter Writer Agent",
    PipelineAgent.REVIEWER: "Reviewer Agent",
    PipelineAgent.USER: "Bạn",
}

CAPABILITIES = (
    "- Gửi CV để nhận danh sách việc làm phù hợp kèm điểm so khớp.\n"
    "- Hỏi tìm việc theo vị trí, kỹ năng, địa điểm.\n"
    "- Dán JD để xem CV đáp ứng bao nhiêu yêu cầu.\n"
    "- Nhờ nhận xét CV và gợi ý chỉnh sửa.\n"
    "- Hỏi lộ trình học kỹ năng cho vị trí mong muốn.\n"
    "- Nhờ viết thư ứng tuyển cho một công việc.\n"
    "- Phản biện kết quả trước (ví dụ: \"tôi có Docker mà\"): agent phụ trách "
    "sẽ kiểm chứng với CV rồi đồng ý hoặc giải thích vì sao giữ nguyên."
)

MATCH_GOALS = frozenset({UserGoal.RECOMMEND_JOBS, UserGoal.MATCH_JOB})


def rule_verdict(score: float, *, missing_mandatory: bool) -> JobVerdict:
    if score >= 70 and not missing_mandatory:
        return JobVerdict.APPLY_NOW
    if score >= 50:
        return JobVerdict.APPLY_AFTER_UPSKILLING
    if score >= 35:
        return JobVerdict.STRETCH
    return JobVerdict.NOT_RECOMMENDED


def _at(company: str | None) -> str:
    return f" tại {company}" if company else ""


class AnswerComposer:
    def __init__(
        self,
        *,
        llm: BaseChatModel | None,
        structured_output_method: str = "function_calling",
        timeout_seconds: float = 90.0,
        max_jobs: int = 5,
        max_listings: int = 8,
    ) -> None:
        self._structured_llm = (
            llm.with_structured_output(
                FinalRecommendationDraft, method=structured_output_method
            )
            if llm is not None
            else None
        )
        self._timeout_seconds = timeout_seconds
        self._max_jobs = max_jobs
        self._max_listings = max_listings

    async def recommend(
        self,
        *,
        request: str = "",
        analysis: RequestAnalysis | None = None,
        history: Sequence[ConversationTurn] = (),
        previous_jobs: Sequence[JobPosting] = (),
        plan: Sequence[PipelineAgent] = (),
        candidate: CandidateProfile | None = None,
        completeness: CVCompleteness | None = None,
        parsed_jobs: Sequence[ParsedJob] = (),
        outcomes: Sequence[JobMatchOutcome] = (),
        reviews: Sequence[ReviewDecision] = (),
        stats: RecommendationStats | None = None,
        cv_review: CVAnalysisResult | None = None,
        career_plan: CareerAdviceResult | None = None,
        cover_letter: CoverLetterResult | None = None,
        cover_letter_job: JobPosting | None = None,
        market_demand: Sequence[SkillDemand] = (),
        market_outlook: Sequence[MarketOutlook] = (),
        critique_responses: Sequence[CritiqueResponse] = (),
        exchanges: Sequence[str] = (),
        agent_errors: dict[str, str] | None = None,
        limitations: Sequence[str] = (),
        follow_up_question: str | None = None,
    ) -> FinalRecommendation:
        goals = list(analysis.goals) if analysis else [UserGoal.GENERAL]
        limitations = list(limitations)
        follow_up_question = (follow_up_question or "").strip() or None
        missing = list(analysis.missing_inputs) if analysis else []
        errors = dict(agent_errors or {})
        jobs = self._rank(parsed_jobs, outcomes)
        listings = (
            []
            if PipelineAgent.MATCHING in plan
            else self._listings(parsed_jobs, start=len(jobs) + 1)
        )
        by_id = {job.job.job_id: job.job for job in parsed_jobs}
        postings = [by_id[job.job_id] for job in jobs if job.job_id in by_id] + [
            by_id[item.job_id] for item in listings if item.job_id in by_id
        ]
        skill_gaps = rule_skill_gaps(jobs, outcomes)
        cv_improvements = (
            rule_cv_improvements(candidate, completeness)
            if candidate is not None
            and completeness is not None
            and cv_review is None
            and set(goals) & MATCH_GOALS
            else []
        )
        stats = stats or RecommendationStats(
            search_rounds=0,
            jobs_found=0,
            jds_parsed=0,
            usable_jds=0,
            jobs_matched=0,
            match_failures=0,
        )
        context = AnswerContext(
            goals=goals,
            missing=missing,
            plan=list(plan),
            candidate=candidate,
            jobs=jobs,
            listings=listings,
            stats=stats,
            cv_review=cv_review,
            career_plan=career_plan,
            cover_letter=cover_letter,
            errors=errors,
            query=analysis.search_query or analysis.target_role if analysis else None,
            critique_responses=list(critique_responses),
            market_demand=list(market_demand),
            market_outlook=list(market_outlook),
            critique_aspect=analysis.critique_aspect if analysis else None,
        )

        base = FinalRecommendation(
            request=request,
            goals=goals,
            headline=rule_headline(context),
            answer=with_follow_up(
                rule_answer(context), limitations, follow_up_question
            ),
            missing_inputs=missing,
            candidate=candidate,
            cv_completeness=completeness,
            recommended_jobs=jobs,
            job_listings=listings,
            skill_gaps=skill_gaps,
            cv_improvements=cv_improvements,
            next_steps=rule_next_steps(context, skill_gaps, cv_improvements),
            cv_review=cv_review,
            career_plan=career_plan,
            cover_letter=cover_letter,
            cover_letter_job=cover_letter_job if cover_letter is not None else None,
            market_demand=list(market_demand),
            market_outlook=list(market_outlook),
            critique_responses=list(critique_responses),
            limitations=limitations,
            follow_up_question=follow_up_question,
            job_postings=postings,
            review=summarize_reviews(reviews),
            stats=stats,
            generated_by="rules",
        )

        # A request that only lacks an input is answered with a question.
        if not plan and UserGoal.GENERAL not in goals:
            return base
        draft = await self._ask_llm(
            base, history=history, previous_jobs=previous_jobs, exchanges=exchanges
        )
        if draft is None:
            return base
        merged = merge_draft(base, draft)
        # The limits and the question are added by rule, so no LLM wording
        # can drop them.
        return merged.model_copy(
            update={
                "answer": with_follow_up(merged.answer, limitations, follow_up_question)
            }
        )

    # ------------------------------------------------------------------
    def _rank(
        self, parsed_jobs: Sequence[ParsedJob], outcomes: Sequence[JobMatchOutcome]
    ) -> list[RecommendedJob]:
        by_id = {job.job.job_id: job for job in parsed_jobs}
        successes = [
            outcome
            for outcome in outcomes
            if outcome.status == MatchOutcomeStatus.SUCCESS
            and outcome.match is not None
            and outcome.job_id in by_id
        ]
        # Jobs the user named come first, then the best found jobs.
        named = [o for o in successes if by_id[o.job_id].job.origin != "search"]
        found = [o for o in successes if by_id[o.job_id].job.origin == "search"]
        found.sort(key=lambda item: item.match.overall_score, reverse=True)  # type: ignore[union-attr]
        chosen = [*named, *found[: self._max_jobs]]

        ranked: list[RecommendedJob] = []
        for rank, outcome in enumerate(chosen, start=1):
            match = outcome.match
            assert match is not None
            parsed = by_id[outcome.job_id]
            job = parsed.job
            mandatory_ids = {
                req.requirement_id for req in parsed.requirements if req.mandatory
            }
            missing_mandatory = [
                item.requirement
                for item in match.evidence
                if item.status == MatchStatus.MISSING
                and item.requirement_id in mandatory_ids
            ]
            _total, matched, partial, missing = requirement_counts(match)
            verdict = rule_verdict(
                match.overall_score, missing_mandatory=bool(missing_mandatory)
            )
            ranked.append(
                RecommendedJob(
                    rank=rank,
                    job_id=job.job_id,
                    title=job.title,
                    company=job.company,
                    location=job.location,
                    source_url=job.source_url,
                    origin=job.origin,
                    seniority_level=job.seniority_level,
                    work_mode=job.work_mode,
                    skills=job.skills[:12],
                    overall_score=match.overall_score,
                    recommendation=match.recommendation,
                    confidence=match.confidence,
                    breakdown=match.breakdown,
                    verdict=verdict,
                    reason=rule_reason(
                        matched, partial, missing, match.strengths, match.gaps
                    ),
                    next_action=rule_next_action(verdict, match.strengths, match.gaps),
                    strengths=match.strengths[:5],
                    gaps=match.gaps[:5],
                    matched_requirements=matched,
                    partial_requirements=partial,
                    missing_requirements=missing,
                    missing_mandatory=missing_mandatory[:5],
                    match_attempts=outcome.attempt,
                    previous_score=outcome.previous_score,
                    verified_evidence=outcome.verified_evidence[:4],
                )
            )
        return ranked

    def _listings(
        self, parsed_jobs: Sequence[ParsedJob], *, start: int
    ) -> list[JobListing]:
        found = [job for job in parsed_jobs if job.job.origin == "search"]
        # Usable descriptions first, then the search order.
        found.sort(
            key=lambda job: (
                not job.quality.is_sufficient,
                job.search_round,
                job.search_rank,
            )
        )
        return [
            JobListing(
                rank=rank,
                job_id=job.job.job_id,
                title=job.job.title,
                company=job.job.company,
                location=job.job.location,
                source_url=job.job.source_url,
                seniority_level=job.job.seniority_level,
                work_mode=job.job.work_mode,
                skills=job.job.skills[:12],
                search_score=job.search_score,
                requirement_count=len(job.requirements),
                is_sufficient=job.quality.is_sufficient,
            )
            for rank, job in enumerate(found[: self._max_listings], start=start)
        ]

    async def _ask_llm(
        self,
        base: FinalRecommendation,
        *,
        history: Sequence[ConversationTurn],
        previous_jobs: Sequence[JobPosting],
        exchanges: Sequence[str] = (),
    ) -> FinalRecommendationDraft | None:
        if self._structured_llm is None:
            return None

        prompt = FINAL_RECOMMENDATION_PROMPT.invoke(
            {
                "request": base.request or "(the user only attached a CV)",
                "goals": ", ".join(
                    f"{goal.value} ({USER_GOAL_LABELS[goal]})" for goal in base.goals
                ),
                "missing_inputs": ", ".join(item.value for item in base.missing_inputs)
                or "none",
                "history": format_history(history),
                "previous_jobs": format_previous_jobs(previous_jobs),
                "results": json.dumps(
                    llm_facts(base, exchanges=exchanges), ensure_ascii=False, default=str
                ),
                # Without the limits and the question: they are added after
                # the LLM's answer.
                "draft_answer": base.answer.removesuffix(
                    follow_up_tail(base.limitations, base.follow_up_question)
                ).rstrip()
                or base.answer,
            }
        )
        for attempt in range(2):
            try:
                result: Any = await asyncio.wait_for(
                    self._structured_llm.ainvoke(prompt),
                    timeout=self._timeout_seconds,
                )
                return (
                    result
                    if isinstance(result, FinalRecommendationDraft)
                    else FinalRecommendationDraft.model_validate(result)
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Final recommendation LLM call failed",
                    extra={"attempt": attempt + 1, "error_type": type(exc).__name__},
                )
        return None


class AnswerContext:
    """What the rule-based answer is written from."""

    def __init__(
        self,
        *,
        goals: list[UserGoal],
        missing: list[MissingInput],
        plan: list[PipelineAgent],
        candidate: CandidateProfile | None,
        jobs: list[RecommendedJob],
        listings: list[JobListing],
        stats: RecommendationStats,
        cv_review: CVAnalysisResult | None,
        career_plan: CareerAdviceResult | None,
        cover_letter: CoverLetterResult | None,
        errors: dict[str, str],
        query: str | None,
        critique_responses: list[CritiqueResponse] | None = None,
        market_demand: list[SkillDemand] | None = None,
        market_outlook: list[MarketOutlook] | None = None,
        critique_aspect: Any = None,
    ) -> None:
        self.goals = goals
        self.missing = missing
        self.plan = plan
        self.candidate = candidate
        self.jobs = jobs
        self.listings = listings
        self.stats = stats
        self.cv_review = cv_review
        self.career_plan = career_plan
        self.cover_letter = cover_letter
        self.errors = errors
        self.query = query
        self.critique_responses = critique_responses or []
        self.market_demand = market_demand or []
        self.market_outlook = market_outlook or []
        self.critique_aspect = critique_aspect

    @property
    def ran(self) -> bool:
        return bool(self.plan)


# --------------------------------------------------------------------------
# What the LLM sees
# --------------------------------------------------------------------------
def llm_facts(
    base: FinalRecommendation, *, exchanges: Sequence[str] = ()
) -> dict[str, Any]:
    facts: dict[str, Any] = {}
    if base.critique_responses:
        facts["critique_responses"] = [
            {
                "agent": item.agent.value,
                "verdict": item.verdict.value,
                "reply": item.reply,
                "evidence": item.evidence,
            }
            for item in base.critique_responses
        ]
    if base.candidate is not None:
        facts["candidate"] = base.candidate.model_dump(
            mode="json", exclude={"source", "location"}, exclude_none=True
        )
    if base.cv_completeness is not None:
        facts["cv_completeness"] = base.cv_completeness.model_dump(mode="json")
    if base.recommended_jobs:
        facts["matched_jobs"] = [
            {
                "ref": f"J{job.rank}",
                "title": job.title,
                "company": job.company,
                "location": job.location,
                "named_by_user": job.origin != "search",
                "fit_score": round(job.overall_score, 1),
                "fit_level": job.recommendation.value,
                "confidence": round(job.confidence, 2),
                "requirements": {
                    "matched": job.matched_requirements,
                    "partial": job.partial_requirements,
                    "missing": job.missing_requirements,
                },
                "missing_mandatory": job.missing_mandatory,
                **(
                    {"previous_fit_score": round(job.previous_score, 1)}
                    if job.previous_score is not None
                    else {}
                ),
                **(
                    {"evidence_verified_by_cv_agent": job.verified_evidence}
                    if job.verified_evidence
                    else {}
                ),
                "strengths": job.strengths,
                "gaps": job.gaps,
                "suggested_verdict": job.verdict.value,
            }
            for job in base.recommended_jobs
        ]
    if base.job_listings:
        facts["found_jobs_not_matched"] = [
            {
                "ref": f"J{item.rank}",
                "title": item.title,
                "company": item.company,
                "location": item.location,
                "skills": item.skills[:8],
            }
            for item in base.job_listings
        ]
    if base.cv_review is not None:
        review = base.cv_review
        facts["cv_review"] = {
            "overall_score": round(review.overall_score),
            "quality_level": review.quality_level.value,
            "summary": review.summary,
            "strengths": [item.finding for item in review.strengths[:4]],
            "weaknesses": [item.finding for item in review.weaknesses[:4]],
            "top_improvements": [item.suggestion for item in review.improvements[:4]],
        }
    if base.career_plan is not None:
        plan = base.career_plan
        facts["career_plan"] = {
            "career_goal": plan.career_goal,
            "summary": plan.summary,
            "recommended_roles": [role.role_title for role in plan.recommended_roles],
            "top_priority_skills": plan.top_priority_skills,
            "roadmap": [f"{step.title} ({step.timeframe})" for step in plan.roadmap],
        }
    if base.market_demand:
        facts["market_demand"] = [
            {"skill": item.skill, "open_jobs": item.jobs} for item in base.market_demand
        ]
    if base.market_outlook:
        facts["market_outlook"] = [
            {
                "role": item.role,
                "jobs": item.jobs,
                "data_months": item.window,
                "summary": outlook_note(item),
                "caveats": item.caveats,
            }
            for item in base.market_outlook
        ]
    if base.cover_letter is not None:
        facts["cover_letter"] = {
            "written": True,
            "word_count": base.cover_letter.word_count,
            "grounding_warnings": base.cover_letter.grounding_warnings,
            "note": "The full letter is shown to the user below your answer.",
        }
    if exchanges:
        facts["agent_exchanges"] = list(exchanges)[:10]
    facts["stats"] = base.stats.model_dump(mode="json")
    notes = [
        *(
            f"{revision.target.value} was asked to redo its work: {revision.reason}"
            for revision in base.review.revisions
        ),
        *base.review.remaining_issues,
    ]
    if notes:
        facts["reviewer_notes"] = notes
    if base.limitations:
        facts["limitations"] = base.limitations
    if base.follow_up_question:
        facts["follow_up_question"] = base.follow_up_question
    return facts


# --------------------------------------------------------------------------
# Rule-based parts (the base and the fallback)
# --------------------------------------------------------------------------
def merge_draft(
    base: FinalRecommendation, draft: FinalRecommendationDraft
) -> FinalRecommendation:
    advice = {item.job_ref.strip().upper(): item for item in draft.job_advice}
    jobs = []
    for job in base.recommended_jobs:
        item = advice.get(f"J{job.rank}")
        if item is None:
            jobs.append(job)
            continue
        jobs.append(
            job.model_copy(
                update={
                    "verdict": item.verdict,
                    "reason": item.reason,
                    "next_action": item.next_action,
                }
            )
        )
    has_matches = bool(base.recommended_jobs)
    return base.model_copy(
        update={
            "headline": draft.headline,
            "answer": draft.answer,
            "recommended_jobs": jobs,
            "skill_gaps": (draft.skill_gaps if has_matches else []) or base.skill_gaps,
            "cv_improvements": (draft.cv_improvements if base.cv_improvements else [])
            or base.cv_improvements,
            "next_steps": draft.next_steps or base.next_steps,
            "generated_by": "llm",
        }
    )


def with_follow_up(
    answer: str, limitations: Sequence[str], question: str | None
) -> str:
    """The answer, then the limits the run stopped at and the one question
    that lets the user improve weak results (plain chat text, no buttons)."""
    end = follow_up_tail(limitations, question)
    if not end:
        return answer
    # Strip what an earlier pass appended before adding it again.
    body = answer.removesuffix(end).rstrip()
    room = 4_000 - len(end) - 2
    return (f"{body[:room].rstrip()}\n\n{end}" if body else end)[:4_000]


def follow_up_tail(limitations: Sequence[str], question: str | None) -> str:
    tail = [f"**Lưu ý:** {note}" for note in limitations]
    if question:
        tail.append(f"**Để kết quả tốt hơn:** {question}")
    return "\n\n".join(tail)


def summarize_reviews(reviews: Sequence[ReviewDecision]) -> ReviewSummary:
    revisions = [
        ReviewRevision(round=review.round, target=review.target, reason=review.reason)
        for review in reviews
        if not review.approved and review.target is not None
    ]
    approved = next((review for review in reversed(reviews) if review.approved), None)
    return ReviewSummary(
        rounds=len(reviews),
        revisions=revisions,
        approved_reason=approved.reason if approved else None,
        remaining_issues=[issue.message for issue in approved.issues]
        if approved
        else [],
    )


def rule_reason(
    matched: int, partial: int, missing: int, strengths: list[str], gaps: list[str]
) -> str:
    total = matched + partial + missing
    parts = []
    if total:
        parts.append(
            f"Đáp ứng {matched}/{total} yêu cầu"
            + (f", {partial} yêu cầu đáp ứng một phần" if partial else "")
            + "."
        )
    if strengths:
        parts.append(f"Điểm mạnh: {'; '.join(strengths[:2])}.")
    if gaps:
        parts.append(f"Còn thiếu: {'; '.join(gaps[:2])}.")
    return " ".join(parts) or "Chưa đủ bằng chứng để đánh giá chi tiết."


def rule_next_action(verdict: JobVerdict, strengths: list[str], gaps: list[str]) -> str:
    if verdict == JobVerdict.APPLY_NOW:
        focus = strengths[0] if strengths else "các kinh nghiệm liên quan"
        return f"Ứng tuyển ngay, nhấn mạnh {focus} trong CV và thư ứng tuyển."
    if verdict == JobVerdict.APPLY_AFTER_UPSKILLING:
        gap = gaps[0] if gaps else "các yêu cầu còn thiếu"
        return f"Bổ sung {gap} rồi ứng tuyển."
    if verdict == JobVerdict.STRETCH:
        gap = gaps[0] if gaps else "các yêu cầu còn thiếu"
        return f"Chỉ ứng tuyển khi đã có dự án hoặc kinh nghiệm chứng minh {gap}."
    return "Ưu tiên các công việc phù hợp hơn trong danh sách."


def rule_skill_gaps(
    jobs: Sequence[RecommendedJob], outcomes: Sequence[JobMatchOutcome]
) -> list[SkillGapAdvice]:
    recommended = {job.job_id for job in jobs}
    best = jobs[0].job_id if jobs else None
    counts: Counter[str] = Counter()
    labels: dict[str, str] = {}
    in_best: set[str] = set()
    for outcome in outcomes:
        if outcome.job_id not in recommended or outcome.match is None:
            continue
        for item in outcome.match.evidence:
            if (
                item.status != MatchStatus.MISSING
                or item.dimension != MatchDimension.TECHNICAL_SKILLS
                or len(item.requirement) > 60
            ):
                continue
            key = item.requirement.casefold()
            counts[key] += 1
            labels.setdefault(key, item.requirement)
            if outcome.job_id == best:
                in_best.add(key)

    gaps: list[SkillGapAdvice] = []
    for key, count in counts.most_common(5):
        skill = labels[key]
        priority = (
            AdvicePriority.HIGH
            if count >= 2 or key in in_best
            else AdvicePriority.MEDIUM
        )
        gaps.append(
            SkillGapAdvice(
                skill=skill,
                priority=priority,
                reason=(
                    f"Được yêu cầu ở {count} công việc được so khớp nhưng CV "
                    "chưa thể hiện."
                ),
                action=(
                    f"Học {skill} và làm một dự án nhỏ có dùng {skill}, sau đó "
                    "đưa vào CV."
                ),
            )
        )
    return gaps


def rule_cv_improvements(
    candidate: CandidateProfile, completeness: CVCompleteness
) -> list[str]:
    items = [
        f"Bổ sung phần {CV_SECTION_GAP_LABELS[gap]} vào CV."
        for gap in completeness.missing_sections
    ]
    items.extend(candidate.missing_information)
    if not completeness.has_summary:
        items.append("Thêm một đoạn tóm tắt nghề nghiệp 2-3 câu ở đầu CV.")
    if completeness.needs_review:
        items.append(
            "Một số thông tin trong CV khó đọc tự động; hãy dùng PDF có văn bản "
            "(không phải ảnh chụp) và bố cục một cột."
        )
    return list(dict.fromkeys(items))[:6]


def missing_question(missing: Sequence[MissingInput]) -> str:
    parts = [MISSING_INPUT_QUESTIONS[item] for item in missing]
    if not parts:
        return ""
    text = parts[0] + "".join(f", và {part}" for part in parts[1:])
    return text[0].upper() + text[1:] + "."


def _matches_text(ctx: AnswerContext) -> str:
    jobs = ctx.jobs
    if not jobs:
        if PipelineAgent.MATCHING in ctx.plan:
            return (
                f"Mình đã tìm {ctx.stats.jobs_found} tin tuyển dụng nhưng chưa có việc "
                "nào đủ dữ liệu để so khớp với CV của bạn."
            )
        return ""
    counts = Counter(job.verdict for job in jobs)
    verdicts = ", ".join(
        f"{count} việc {VERDICT_LABELS[verdict]}" for verdict, count in counts.items()
    )
    best = max(jobs, key=lambda job: job.overall_score)
    named = [job for job in jobs if job.origin != "search"]
    lines = []
    for job in named[:3]:
        before = (
            f" (lần trước {job.previous_score:.0f}/100)"
            if job.previous_score is not None
            and abs(job.previous_score - job.overall_score) >= 1
            else ""
        )
        lines.append(
            f"Với công việc **{job.title}**{_at(job.company)}, CV của bạn đạt "
            f"**{job.overall_score:.0f}/100**{before} ({VERDICT_LABELS[job.verdict]}). "
            f"{job.reason}"
        )
    if len(jobs) > len(named):
        lines.append(
            f"Mình đã so khớp CV với {ctx.stats.jobs_matched} công việc: {verdicts}. "
            f"Phù hợp nhất là **{best.title}**{_at(best.company)} "
            f"({best.overall_score:.0f}/100)."
        )
    return "\n\n".join(lines)


def _listings_text(ctx: AnswerContext) -> str:
    if not ctx.listings:
        if PipelineAgent.JOB_SEARCH in ctx.plan and not ctx.jobs:
            return "Mình chưa tìm thấy tin tuyển dụng nào phù hợp với yêu cầu."
        return ""
    topic = f' cho "{ctx.query}"' if ctx.query else ""
    lines = [
        f"- J{item.rank}: {item.title}{_at(item.company)}"
        + (f" ({item.location})" if item.location else "")
        for item in ctx.listings[:5]
    ]
    return f"Mình tìm thấy {len(ctx.listings)} tin tuyển dụng{topic}:\n" + "\n".join(
        lines
    )


def _cv_review_text(ctx: AnswerContext) -> str:
    review = ctx.cv_review
    if review is None:
        if UserGoal.REVIEW_CV in ctx.goals and ctx.ran:
            return "Lần này mình chưa đánh giá được CV, bạn thử gửi lại sau nhé."
        return ""
    return (
        f"CV của bạn đạt **{review.overall_score:.0f}/100** "
        f"({QUALITY_LABELS[review.quality_level]}). {review.summary}"
    )


def _career_text(ctx: AnswerContext) -> str:
    plan = ctx.career_plan
    if plan is None:
        if UserGoal.CAREER_PLAN in ctx.goals and ctx.ran:
            return (
                "Lần này mình chưa lập được lộ trình nghề nghiệp, bạn thử lại sau nhé."
            )
        return ""
    skills = ", ".join(plan.top_priority_skills[:5])
    demand = ", ".join(
        f"{item.skill} ({item.jobs} tin)"
        for item in sorted(ctx.market_demand, key=lambda item: item.jobs, reverse=True)[:5]
    )
    return (
        f"**Mục tiêu:** {plan.career_goal}\n\n{plan.summary}"
        + (f"\n\nKỹ năng nên ưu tiên: {skills}." if skills else "")
        + (f"\n\nNhu cầu thị trường (số tin đang tuyển): {demand}." if demand else "")
        + (f"\n\n{outlook_text(ctx.market_outlook)}" if ctx.market_outlook else "")
    )


def outlook_text(outlooks: Sequence[MarketOutlook]) -> str:
    """The market tools' numbers and their caveats, without any forecast."""
    lines = "\n".join(f"- {outlook_note(item)}" for item in outlooks)
    caveats = list(dict.fromkeys(c for item in outlooks for c in item.caveats))[:3]
    return (
        "Số liệu từ kho tin tuyển dụng:\n"
        + lines
        + (f"\n\nLưu ý: {' '.join(caveats)}" if caveats else "")
    )


def _cover_letter_text(ctx: AnswerContext) -> str:
    letter = ctx.cover_letter
    if letter is None:
        # Only when the writer worked: a letter skipped for a missing input
        # (or an approved letter kept) is asked about instead.
        if PipelineAgent.COVER_LETTER_WRITER in ctx.plan:
            return "Lần này mình chưa viết được thư ứng tuyển, bạn thử lại sau nhé."
        return ""
    text = f"Mình đã viết thư ứng tuyển ({letter.word_count} từ) ở bên dưới."
    if letter.grounding_warnings:
        text += (
            " Hãy kiểm tra lại các chi tiết sau vì chúng chưa có trong CV: "
            + "; ".join(letter.grounding_warnings[:3])
            + "."
        )
    return text


def critique_text(responses: Sequence[CritiqueResponse]) -> str:
    return "\n\n".join(
        f"**{AGENT_LABELS[item.agent]}** ({CRITIQUE_VERDICT_LABELS[item.verdict]}): "
        f"{item.reply}"
        for item in responses
    )


def _critique_sections(ctx: AnswerContext) -> list[str]:
    from app.schemas.recommendation import CritiqueAspect

    sections = [critique_text(ctx.critique_responses)]
    aspect = ctx.critique_aspect
    if aspect == CritiqueAspect.JOB_FIT:
        sections.append(_matches_text(ctx))
    elif aspect == CritiqueAspect.JOB_PREFERENCE:
        sections.append(_matches_text(ctx) or _listings_text(ctx))
    elif aspect == CritiqueAspect.CV_REVIEW:
        sections.append(_cv_review_text(ctx))
    elif aspect == CritiqueAspect.CAREER_PLAN:
        sections.append(_career_text(ctx))
    elif aspect == CritiqueAspect.COVER_LETTER:
        sections.append(_cover_letter_text(ctx))
    return sections


def rule_answer(ctx: AnswerContext) -> str:
    sections: list[str] = []
    for goal in ctx.goals:
        if goal == UserGoal.CRITIQUE:
            sections.extend(_critique_sections(ctx))
            continue
        if goal in MATCH_GOALS:
            sections.append(_matches_text(ctx))
        elif goal == UserGoal.SEARCH_JOBS:
            sections.append(_matches_text(ctx) or _listings_text(ctx))
        elif goal == UserGoal.REVIEW_CV:
            sections.append(_cv_review_text(ctx))
        elif goal == UserGoal.CAREER_PLAN:
            sections.append(_career_text(ctx))
        elif goal == UserGoal.COVER_LETTER:
            sections.append(_cover_letter_text(ctx))
    question = missing_question(
        [item for item in ctx.missing if item != MissingInput.LETTER_REWRITE]
    )
    if question:
        sections.append(
            ("Để làm tiếp phần còn lại, " if any(sections) else "")
            + (question[0].lower() + question[1:] if any(sections) else question)
        )
    if MissingInput.LETTER_REWRITE in ctx.missing:
        # Not a missing input to ask "to go on": the letter is kept on purpose.
        sections.append(missing_question([MissingInput.LETTER_REWRITE]))
    answer = "\n\n".join(dict.fromkeys(section for section in sections if section))
    if not answer:
        answer = (
            "Mình là trợ lý tìm việc. Bạn có thể nhắn tự nhiên, ví dụ:\n" + CAPABILITIES
        )
    return answer[:4_000]


def rule_headline(ctx: AnswerContext) -> str:
    if not ctx.ran and ctx.missing == [MissingInput.LETTER_REWRITE]:
        return "Bạn đã duyệt thư ứng tuyển cho việc này rồi."
    if not ctx.ran and ctx.missing:
        return "Mình cần thêm thông tin để trả lời."
    goal = ctx.goals[0] if ctx.goals else UserGoal.GENERAL
    if goal == UserGoal.CRITIQUE and ctx.critique_responses:
        verdicts = {item.verdict for item in ctx.critique_responses}
        if verdicts == {CritiqueVerdict.ACCEPTED}:
            return "Bạn nói đúng: mình đã kiểm chứng và cập nhật kết quả."
        if verdicts == {CritiqueVerdict.REJECTED}:
            return "Mình đã kiểm chứng lại nhưng chưa đủ bằng chứng để thay đổi kết quả."
        return "Mình đã kiểm chứng lại và điều chỉnh một phần kết quả."
    if goal in MATCH_GOALS or (goal == UserGoal.SEARCH_JOBS and ctx.jobs):
        if not ctx.jobs:
            return "Chưa có công việc đủ dữ liệu để so khớp với CV."
        best = max(ctx.jobs, key=lambda job: job.overall_score)
        apply_now = [job for job in ctx.jobs if job.verdict == JobVerdict.APPLY_NOW]
        if apply_now:
            return (
                f"Có {len(apply_now)} công việc bạn nên ứng tuyển ngay, "
                f"phù hợp nhất là "
                f"{best.title}{_at(best.company)} ({best.overall_score:.0f}/100)."
            )
        return (
            f"Công việc gần nhất với hồ sơ là {best.title}{_at(best.company)} "
            f"({best.overall_score:.0f}/100); cần bổ sung kỹ năng trước khi ứng tuyển."
        )
    if goal == UserGoal.SEARCH_JOBS:
        if not ctx.listings:
            return "Chưa tìm thấy tin tuyển dụng phù hợp."
        return f"Tìm thấy {len(ctx.listings)} tin tuyển dụng phù hợp với yêu cầu."
    if goal == UserGoal.REVIEW_CV and ctx.cv_review is not None:
        return (
            f"CV đạt {ctx.cv_review.overall_score:.0f}/100 "
            f"({QUALITY_LABELS[ctx.cv_review.quality_level]})."
        )
    if goal == UserGoal.CAREER_PLAN and ctx.career_plan is not None:
        return (
            f"Lộ trình {len(ctx.career_plan.roadmap)} giai đoạn: "
            f"{ctx.career_plan.career_goal}"
        )[:300]
    if goal == UserGoal.COVER_LETTER and ctx.cover_letter is not None:
        return "Thư ứng tuyển đã sẵn sàng."
    if goal == UserGoal.GENERAL:
        return "Trợ lý tìm việc"
    return "Chưa hoàn thành được yêu cầu lần này."


def rule_next_steps(
    ctx: AnswerContext,
    skill_gaps: Sequence[SkillGapAdvice],
    cv_improvements: Sequence[str],
) -> list[str]:
    steps = [
        f"Ứng tuyển {job.title}{_at(job.company)}."
        for job in ctx.jobs
        if job.verdict == JobVerdict.APPLY_NOW
    ][:2]
    if cv_improvements:
        steps.append(f"Cập nhật CV: {cv_improvements[0]}")
    if ctx.cv_review is not None:
        steps.extend(
            f"Sửa CV: {item.suggestion}"[:300]
            for item in ctx.cv_review.improvements[:2]
        )
    if skill_gaps:
        steps.append(
            "Học bổ sung: " + ", ".join(gap.skill for gap in skill_gaps[:3]) + "."
        )
    if ctx.career_plan is not None:
        steps.extend(action.action[:300] for action in ctx.career_plan.next_actions[:2])
    later = [
        job for job in ctx.jobs if job.verdict == JobVerdict.APPLY_AFTER_UPSKILLING
    ][:1]
    steps.extend(f"Sau đó ứng tuyển {job.title}{_at(job.company)}." for job in later)
    if ctx.listings and not ctx.jobs:
        steps.append("Gửi CV để mình so khớp và xếp hạng các công việc vừa tìm được.")
    if ctx.jobs and UserGoal.COVER_LETTER not in ctx.goals:
        steps.append(
            f'Nhắn "viết thư ứng tuyển cho việc J{ctx.jobs[0].rank}" nếu bạn muốn '
            "ứng tuyển."
        )
    return list(dict.fromkeys(steps))[:6]

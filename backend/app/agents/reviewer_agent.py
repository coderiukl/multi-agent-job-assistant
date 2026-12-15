"""Reviewer Agent: the quality gate of the assistant workflow.

Goal: no result reaches the user while a fixable quality problem remains.

Automatic checks (tools) look at the outputs of the agents the
Orchestrator planned for this request, and only at those:

* CV Agent     - is a section the matching needs missing from the CV?
* Job Search   - are enough of the found job descriptions usable?
* Matching     - did a match fail, is its confidence very low, or does its
                 score contradict its own requirement evidence?
* Cover letter - did writing fail, or does the letter claim things the CV
                 does not support?

An LLM with two tools (``ApproveRecommendation`` / ``RequestRevision``)
reads those findings plus a summary of the results and decides: send the
work back to one agent with feedback (a ``feedback`` message), or approve
so the Orchestrator can answer. Its loop spans the graph: the agent redoes
its work, the steps after it run again, and the Reviewer observes the new
results and decides again. Each target may be sent back at most
``max_revisions`` times, so the loop always ends. Without an LLM, or when it
fails or picks a target that is not allowed, the checks decide (upstream
problems first).
"""

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, Field, ValidationError

from app.prompts.reviewer import REVIEWER_SYSTEM_PROMPT, REVIEWER_TASK_TEMPLATE
from app.schemas.agent_protocol import DecisionSource
from app.schemas.cover_letter import CoverLetterResult
from app.schemas.job_matching import JobMatchingResult, MatchStatus
from app.schemas.recommendation import (
    CV_SECTION_GAP_LABELS,
    CandidateProfile,
    CVCompleteness,
    JobMatchOutcome,
    MatchOutcomeStatus,
    ParsedJob,
    PipelineAgent,
    ReviewDecision,
    ReviewIssue,
    ReviewTarget,
    SearchRound,
)

logger = logging.getLogger(__name__)

ReviewerMode = Literal["llm_always", "llm_on_issue", "rules"]

# Upstream problems first: fixing them changes everything downstream.
TARGET_PRIORITY: tuple[ReviewTarget, ...] = (
    ReviewTarget.CV,
    ReviewTarget.JOB_SEARCH,
    ReviewTarget.MATCHING,
    ReviewTarget.COVER_LETTER_WRITER,
)

# The job recommendation pipeline (when a view does not say otherwise).
RECOMMENDATION_PLAN: tuple[PipelineAgent, ...] = (
    PipelineAgent.CV,
    PipelineAgent.JOB_SEARCH,
    PipelineAgent.MATCHING,
    PipelineAgent.REVIEWER,
)

# Failures that a second attempt cannot fix.
PERMANENT_ERRORS = frozenset({"NOT_CONFIGURED", "NO_TARGET_JOB"})

HIGH_SCORE = 70.0
LOW_SCORE = 40.0
LOW_COVERAGE = 0.4
HIGH_COVERAGE = 0.75
LOW_CONFIDENCE = 0.35
MIN_REQUIREMENTS_FOR_CONSISTENCY = 3


# --------------------------------------------------------------------------
# Tools bound to the Reviewer LLM (class name = tool name).
# --------------------------------------------------------------------------
class ApproveRecommendation(BaseModel):
    """The results are good enough (or another round would not improve
    them): continue to the final recommendation."""

    reason: str = Field(
        min_length=1,
        max_length=400,
        description="One or two Vietnamese sentences: why the results can be shown.",
    )


class RequestRevision(BaseModel):
    """Send the work back to one agent with feedback because a quality
    check failed. Only targets listed as allowed may be chosen."""

    target: ReviewTarget = Field(
        description=(
            "cv_agent, job_search_agent, matching_agent or cover_letter_agent."
        )
    )
    reason: str = Field(
        min_length=1,
        max_length=600,
        description=(
            "Vietnamese feedback addressed to the target agent: what is wrong "
            "and what to do differently."
        ),
    )
    job_refs: list[str] = Field(
        default_factory=list,
        max_length=10,
        description=(
            "matching_agent only: refs (e.g. J2) of the jobs to evaluate again."
        ),
    )
    search_query: str | None = Field(
        default=None,
        max_length=200,
        description="job_search_agent only: a better search query.",
    )


@dataclass(frozen=True)
class ReviewerView:
    """What the Reviewer sees of the shared state."""

    round: int
    completeness: CVCompleteness | None
    candidate: CandidateProfile | None
    search_rounds: Sequence[SearchRound]
    parsed_jobs: Sequence[ParsedJob]
    outcomes: Sequence[JobMatchOutcome]
    # Revisions each target may still be sent back for.
    remaining: Mapping[ReviewTarget, int] = field(default_factory=dict)
    min_usable_jds: int = 3
    # The steps the Orchestrator planned: only their work is checked.
    plan: Sequence[PipelineAgent] = RECOMMENDATION_PLAN
    request: str = ""
    cover_letter: CoverLetterResult | None = None
    agent_errors: Mapping[str, str] = field(default_factory=dict)

    def planned(self, agent: PipelineAgent) -> bool:
        return agent in self.plan

    @property
    def searched_jobs(self) -> list[ParsedJob]:
        return [job for job in self.parsed_jobs if job.job.origin == "search"]


def requirement_counts(match: JobMatchingResult) -> tuple[int, int, int, int]:
    """(total, matched, partial, missing) requirements of one match."""
    statuses = [
        item.status
        for item in match.evidence
        if item.status != MatchStatus.NOT_APPLICABLE
    ]
    return (
        len(statuses),
        statuses.count(MatchStatus.MATCHED),
        statuses.count(MatchStatus.PARTIAL),
        statuses.count(MatchStatus.MISSING),
    )


def find_issues(view: ReviewerView) -> list[ReviewIssue]:
    """The automatic quality checks, in target priority order."""
    issues: list[ReviewIssue] = []

    if (
        view.planned(PipelineAgent.CV)
        and view.completeness is not None
        and view.completeness.missing_sections
    ):
        sections = ", ".join(
            CV_SECTION_GAP_LABELS[gap] for gap in view.completeness.missing_sections
        )
        issues.append(
            ReviewIssue(
                target=ReviewTarget.CV,
                code="cv_missing_sections",
                message=f"CV thiếu thông tin: {sections}.",
            )
        )

    if view.planned(PipelineAgent.JOB_SEARCH):
        issues.extend(_search_issues(view))
    if view.planned(PipelineAgent.MATCHING):
        issues.extend(_matching_issues(view))
    if view.planned(PipelineAgent.COVER_LETTER_WRITER):
        issues.extend(_cover_letter_issues(view))
    return issues


def _search_issues(view: ReviewerView) -> list[ReviewIssue]:
    searched = view.searched_jobs
    usable = [job for job in searched if job.quality.is_sufficient]
    if not searched:
        return [
            ReviewIssue(
                target=ReviewTarget.JOB_SEARCH,
                code="no_jobs_found",
                message="Không tìm thấy tin tuyển dụng nào phù hợp với yêu cầu.",
            )
        ]
    if len(usable) < view.min_usable_jds:
        return [
            ReviewIssue(
                target=ReviewTarget.JOB_SEARCH,
                code="too_few_usable_jds",
                message=(
                    f"JD thiếu dữ liệu: chỉ {len(usable)}/{len(searched)} JD "
                    f"đủ dữ liệu để phân tích (cần ít nhất {view.min_usable_jds})."
                ),
                job_ids=[
                    job.job.job_id for job in searched if not job.quality.is_sufficient
                ],
            )
        ]
    return []


def _matching_issues(view: ReviewerView) -> list[ReviewIssue]:
    issues: list[ReviewIssue] = []

    failed = [
        outcome.job_id
        for outcome in view.outcomes
        if outcome.status != MatchOutcomeStatus.SUCCESS
    ]
    if failed:
        issues.append(
            ReviewIssue(
                target=ReviewTarget.MATCHING,
                code="match_failed",
                message=f"{len(failed)} lần so khớp bị lỗi hoặc quá thời gian.",
                job_ids=failed,
            )
        )

    wrong: list[str] = []
    notes: list[str] = []
    for outcome in view.outcomes:
        match = outcome.match
        if outcome.status != MatchOutcomeStatus.SUCCESS or match is None:
            continue
        note = match_inconsistency(match)
        if note is not None:
            wrong.append(outcome.job_id)
            notes.append(note)
    if wrong:
        issues.append(
            ReviewIssue(
                target=ReviewTarget.MATCHING,
                code="score_evidence_mismatch",
                message="Kết quả so khớp đáng ngờ: " + " ".join(notes[:3]),
                job_ids=wrong,
            )
        )
    return issues


def _cover_letter_issues(view: ReviewerView) -> list[ReviewIssue]:
    letter = view.cover_letter
    if letter is None:
        error = view.agent_errors.get(PipelineAgent.COVER_LETTER_WRITER.value)
        if error in PERMANENT_ERRORS:
            return []
        return [
            ReviewIssue(
                target=ReviewTarget.COVER_LETTER_WRITER,
                code="cover_letter_failed",
                message=f"Không viết được thư ứng tuyển ({error or 'lỗi'}).",
            )
        ]
    if letter.grounding_warnings:
        return [
            ReviewIssue(
                target=ReviewTarget.COVER_LETTER_WRITER,
                code="cover_letter_ungrounded",
                message=(
                    "Thư ứng tuyển có chi tiết không tìm thấy trong CV: "
                    + "; ".join(letter.grounding_warnings[:3])
                )[:600],
            )
        ]
    return []


def match_inconsistency(match: JobMatchingResult) -> str | None:
    total, matched, partial, _missing = requirement_counts(match)
    if match.confidence < LOW_CONFIDENCE:
        return f"Độ tin cậy chỉ {match.confidence:.2f}."
    if total < MIN_REQUIREMENTS_FOR_CONSISTENCY:
        return None
    coverage = (matched + 0.5 * partial) / total
    score = match.overall_score
    if score >= HIGH_SCORE and coverage < LOW_COVERAGE:
        return (
            f"Điểm {score:.0f} cao nhưng chỉ {matched}/{total} yêu cầu có bằng "
            "chứng đáp ứng."
        )
    if score < LOW_SCORE and coverage >= HIGH_COVERAGE:
        return f"Điểm {score:.0f} thấp dù {matched}/{total} yêu cầu được đáp ứng."
    return None


class ReviewerAgent:
    def __init__(
        self,
        *,
        llm: BaseChatModel | None = None,
        mode: ReviewerMode = "llm_always",
        timeout_seconds: float = 60.0,
    ) -> None:
        self._llm = (
            llm.bind_tools([ApproveRecommendation, RequestRevision]) if llm else None
        )
        self._mode: ReviewerMode = mode if llm is not None else "rules"
        self._timeout_seconds = timeout_seconds

    @property
    def mode(self) -> ReviewerMode:
        return self._mode

    async def review(self, view: ReviewerView) -> ReviewDecision:
        issues = find_issues(view)
        refs = job_refs(view.parsed_jobs)
        allowed = self._allowed_targets(view, issues)
        default = self._rule_decision(view, issues, allowed)

        if not self._should_consult(issues, allowed):
            return default

        decision = await self._ask_llm(view, issues, allowed, refs, default)
        if decision is None:
            return default.model_copy(update={"source": DecisionSource.FALLBACK})
        return decision

    # ------------------------------------------------------------------
    @staticmethod
    def _allowed_targets(
        view: ReviewerView, issues: Sequence[ReviewIssue]
    ) -> list[ReviewTarget]:
        with_issue = {issue.target for issue in issues}
        allowed: list[ReviewTarget] = []
        for target in TARGET_PRIORITY:
            if not view.planned(PipelineAgent(target.value)):
                continue
            if view.remaining.get(target, 0) <= 0:
                continue
            # Re-reading a CV that has every section cannot add anything,
            # nothing can be re-matched before a match exists, and a sound
            # cover letter is not rewritten.
            if (
                target in (ReviewTarget.CV, ReviewTarget.COVER_LETTER_WRITER)
                and target not in with_issue
            ):
                continue
            if target == ReviewTarget.MATCHING and not view.outcomes:
                continue
            allowed.append(target)
        return allowed

    def _should_consult(
        self, issues: Sequence[ReviewIssue], allowed: Sequence[ReviewTarget]
    ) -> bool:
        if self._llm is None or self._mode == "rules" or not allowed:
            return False
        if self._mode == "llm_always":
            return True
        return any(issue.target in allowed for issue in issues)

    @staticmethod
    def _rule_decision(
        view: ReviewerView,
        issues: Sequence[ReviewIssue],
        allowed: Sequence[ReviewTarget],
    ) -> ReviewDecision:
        for target in TARGET_PRIORITY:
            if target not in allowed:
                continue
            target_issues = [issue for issue in issues if issue.target == target]
            if not target_issues:
                continue
            job_ids = list(
                dict.fromkeys(
                    job_id for issue in target_issues for job_id in issue.job_ids
                )
            )
            return ReviewDecision(
                round=view.round,
                approved=False,
                target=target,
                reason=" ".join(issue.message for issue in target_issues)[:1_000],
                issues=list(issues),
                job_ids=job_ids if target == ReviewTarget.MATCHING else [],
                source=DecisionSource.POLICY,
            )

        reason = (
            "Mọi kiểm tra chất lượng đều đạt."
            if not issues
            else "Không còn lượt sửa phù hợp; chấp nhận kết quả hiện có kèm lưu ý."
        )
        return ReviewDecision(
            round=view.round,
            approved=True,
            reason=reason,
            issues=list(issues),
            source=DecisionSource.POLICY,
        )

    async def _ask_llm(
        self,
        view: ReviewerView,
        issues: Sequence[ReviewIssue],
        allowed: Sequence[ReviewTarget],
        refs: Mapping[str, str],
        default: ReviewDecision,
    ) -> ReviewDecision | None:
        assert self._llm is not None
        prompt = build_review_prompt(view, issues, allowed, refs, default)
        try:
            response = await asyncio.wait_for(
                self._llm.ainvoke(
                    [
                        SystemMessage(content=REVIEWER_SYSTEM_PROMPT),
                        HumanMessage(content=prompt),
                    ]
                ),
                timeout=self._timeout_seconds,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Reviewer LLM decision failed; using the automatic checks",
                extra={"error_type": type(exc).__name__},
            )
            return None

        if not isinstance(response, AIMessage) or not response.tool_calls:
            return None

        call = response.tool_calls[0]
        args = call.get("args") or {}
        try:
            if call.get("name") == ApproveRecommendation.__name__:
                approve = ApproveRecommendation.model_validate(args)
                return ReviewDecision(
                    round=view.round,
                    approved=True,
                    reason=approve.reason,
                    issues=list(issues),
                    source=DecisionSource.LLM,
                )
            if call.get("name") != RequestRevision.__name__:
                return None
            request = RequestRevision.model_validate(args)
        except ValidationError:
            return None

        if request.target not in allowed:
            logger.warning(
                "Reviewer chose a target that is not allowed; using the checks",
                extra={"target": request.target.value},
            )
            return None

        job_ids: list[str] = []
        if request.target == ReviewTarget.MATCHING:
            matched_ids = {outcome.job_id for outcome in view.outcomes}
            job_ids = [
                refs[ref.strip().upper()]
                for ref in request.job_refs
                if ref.strip().upper() in refs
                and refs[ref.strip().upper()] in matched_ids
            ]
            if not job_ids:
                job_ids = list(
                    dict.fromkeys(
                        job_id
                        for issue in issues
                        if issue.target == ReviewTarget.MATCHING
                        for job_id in issue.job_ids
                    )
                )
            if not job_ids:
                return None

        query = (request.search_query or "").strip() or None
        return ReviewDecision(
            round=view.round,
            approved=False,
            target=request.target,
            reason=request.reason,
            issues=list(issues),
            job_ids=list(dict.fromkeys(job_ids)),
            search_query=query if request.target == ReviewTarget.JOB_SEARCH else None,
            source=DecisionSource.LLM,
        )


def job_refs(parsed_jobs: Sequence[ParsedJob]) -> dict[str, str]:
    """Short references (J1, J2, ...) the LLM uses instead of long job ids."""
    return {f"J{index}": job.job.job_id for index, job in enumerate(parsed_jobs, 1)}


def build_review_prompt(
    view: ReviewerView,
    issues: Sequence[ReviewIssue],
    allowed: Sequence[ReviewTarget],
    refs: Mapping[str, str],
    default: ReviewDecision,
) -> str:
    ref_by_id = {job_id: ref for ref, job_id in refs.items()}
    jobs_by_id = {job.job.job_id: job for job in view.parsed_jobs}

    candidate = view.candidate
    plan_text = ", ".join(
        step.value for step in view.plan if step != PipelineAgent.REVIEWER
    )
    candidate_text = (
        f"{candidate.headline} | target roles: {', '.join(candidate.target_roles)} | "
        f"seniority: {candidate.seniority.value} | core skills: "
        f"{', '.join(candidate.core_skills[:10]) or 'none'}"
        if candidate is not None
        else "(no profile)"
    )
    completeness = view.completeness
    completeness_text = (
        f"skills={completeness.skills}, "
        f"work_experiences={completeness.work_experiences}, "
        f"projects={completeness.projects}, educations={completeness.educations}, "
        f"missing sections: "
        f"{', '.join(gap.value for gap in completeness.missing_sections) or 'none'}"
        if completeness is not None
        else "(no CV attached)"
    )

    search_text = (
        "\n".join(
            f"Search round {item.round}: query '{item.query}' -> {item.returned} "
            f"returned, {item.new_jobs} new"
            for item in view.search_rounds
        )
        or "No search ran."
    )
    searched = view.searched_jobs
    insufficient = [job for job in searched if not job.quality.is_sufficient]
    insufficient_text = (
        "Insufficient JDs:\n"
        + "\n".join(
            f"{ref_by_id.get(job.job.job_id, '?')} {job.job.title} | "
            f"{'; '.join(job.quality.issues) or 'too little data'}"
            for job in insufficient[:6]
        )
        if insufficient
        else "Every searched JD is sufficient."
    )
    named = [job for job in view.parsed_jobs if job.job.origin != "search"]
    named_text = (
        "Jobs named by the user: "
        + "; ".join(
            f"{ref_by_id.get(job.job.job_id, '?')} {job.job.title}" for job in named[:5]
        )
        if named
        else "Jobs named by the user: none"
    )

    def sort_key(outcome: JobMatchOutcome) -> float:
        return outcome.match.overall_score if outcome.match is not None else -1.0

    match_lines: list[str] = []
    for outcome in sorted(view.outcomes, key=sort_key, reverse=True)[:8]:
        ref = ref_by_id.get(outcome.job_id, "?")
        job = jobs_by_id.get(outcome.job_id)
        title = (
            f"{job.job.title} | {job.job.company or '-'}"
            if job
            else outcome.job_id[:12]
        )
        match = outcome.match
        if outcome.status != MatchOutcomeStatus.SUCCESS or match is None:
            match_lines.append(
                f"{ref} | {title} | {outcome.status.value.upper()} "
                f"({outcome.error_code or 'error'})"
            )
            continue
        total, matched, partial, missing = requirement_counts(match)
        mandatory_missing = [
            item.requirement
            for item in match.evidence
            if item.status == MatchStatus.MISSING
            and job is not None
            and any(
                req.mandatory and req.requirement_id == item.requirement_id
                for req in job.requirements
            )
        ]
        match_lines.append(
            f"{ref} | {title} | score={match.overall_score:.1f} "
            f"({match.recommendation.value}) | confidence={match.confidence:.2f} | "
            f"requirements: {matched} matched, {partial} partial, {missing} missing "
            f"of {total} | gaps: {'; '.join(match.gaps[:3]) or 'none'}"
            + (
                f" | missing mandatory: {'; '.join(mandatory_missing[:2])}"
                if mandatory_missing
                else ""
            )
            + (f" | attempt {outcome.attempt}" if outcome.attempt > 1 else "")
        )

    issues_text = (
        "\n".join(
            f"- [{issue.target.value}] {issue.code}: {issue.message}"
            + (
                " Jobs: "
                + ", ".join(ref_by_id.get(job_id, "?") for job_id in issue.job_ids[:8])
                if issue.job_ids
                else ""
            )
            for issue in issues
        )
        or "none: every automatic check passed"
    )
    allowed_text = (
        "\n".join(
            f'- RequestRevision(target="{target.value}") '
            f"({view.remaining.get(target, 0)} retry left)"
            for target in allowed
        )
        or "(no revision allowed)"
    )
    letter = view.cover_letter
    if not view.planned(PipelineAgent.COVER_LETTER_WRITER):
        letter_text = "not requested"
    elif letter is None:
        letter_text = "failed: " + (
            view.agent_errors.get(PipelineAgent.COVER_LETTER_WRITER.value) or "error"
        )
    else:
        letter_text = (
            f"{letter.word_count} words; grounding warnings: "
            f"{'; '.join(letter.grounding_warnings[:3]) or 'none'}"
        )
    other_errors = {
        agent: code
        for agent, code in view.agent_errors.items()
        if agent != PipelineAgent.COVER_LETTER_WRITER.value
    }
    errors_text = (
        ", ".join(f"{agent}: {code}" for agent, code in other_errors.items()) or "none"
    )
    default_text = (
        "ApproveRecommendation"
        if default.approved
        else f'RequestRevision(target="{default.target.value}")'
        if default.target is not None
        else "ApproveRecommendation"
    )

    return REVIEWER_TASK_TEMPLATE.format(
        round=view.round,
        request=view.request or "(no message)",
        plan=plan_text or "(none)",
        candidate=candidate_text,
        completeness=completeness_text,
        search_rounds=search_text,
        parsed_count=len(searched),
        usable_count=len(searched) - len(insufficient),
        min_usable=view.min_usable_jds,
        insufficient_jds=insufficient_text,
        named_jobs=named_text,
        cover_letter=letter_text,
        agent_errors=errors_text,
        matches="\n".join(match_lines) or "(no match)",
        issues=issues_text,
        allowed=allowed_text,
        default=default_text,
    )

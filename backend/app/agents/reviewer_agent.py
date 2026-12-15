"""Reviewer Agent: the quality gate of the assistant workflow.

Goal: no result reaches the user while a fixable quality problem remains,
and no weak result reaches the user without a way to improve it.

Its turn:
    automatic checks (rules) over the outputs of the planned agents
    -> observe the findings and a summary of the results
    -> decide (LLM, tool calls):
         InspectMatch(job)        read one match requirement by requirement
         InspectJob(job)          read one job: skills, requirements, data
         CheckRequestFit          how many found jobs share the requested
                                  role or the candidate's core skills
         InspectCoverLetter       read the letter and the CV evidence it cites
         AskCVAgent(question)     query the CV Agent about a doubtful point
         RequestRevision(target)  feedback: send the work back to one agent
         AskUserToClarify(q)      the results are weak and only the user can
                                  improve them: show them with one question
         ApproveRecommendation    the results can be shown
    -> observe -> decide again, within ``max_steps``.

The automatic checks look only at the outputs of the agents the
Orchestrator planned for this request:

* CV Agent     - is a section the matching needs missing from the CV?
* Job Search   - are enough of the found job descriptions usable?
* Matching     - did a match fail, is its confidence very low, or does its
                 score contradict its own requirement evidence?
* Cover letter - did writing fail, or does the letter claim things the CV
                 does not support?

The Reviewer's loop also spans the graph: an agent it sends back redoes its
work, the steps after it run again and the Reviewer reviews the new results.
Each target may be sent back at most ``max_revisions`` times, so that loop
always ends. When no revision is left and the results are still weak (a
problem remains, or even the best job fits poorly), the Reviewer asks the
user instead of looping. Without an LLM, or when it fails, the checks decide
(upstream problems first) and a weak result gets a question written by rule.
"""

import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import BaseModel, Field

from app.agents.base import ActionRejected, LoopOutcome, ToolSpec, run_tool_loop
from app.prompts.reviewer import REVIEWER_SYSTEM_PROMPT, REVIEWER_TASK_TEMPLATE
from app.schemas.agent_protocol import DecisionSource
from app.schemas.cover_letter import CoverLetterResult
from app.schemas.cv_profile import CVProfile
from app.schemas.job_matching import JobMatchingResult, MatchStatus
from app.schemas.recommendation import (
    CV_SECTION_GAP_LABELS,
    CandidateProfile,
    CVCompleteness,
    CVEvidenceAnswer,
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

# Asks the CV Agent a question; returns its answer and the (maybe updated) CV.
AskCV = Callable[[str, list[str]], Awaitable[tuple[CVEvidenceAnswer, CVProfile]]]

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
# Below this, even the best matched job is a weak result worth a question.
WEAK_FIT = 50.0

# Words of a job title that say nothing about the role itself.
GENERIC_TITLE_WORDS = frozenset(
    {
        "senior", "junior", "middle", "mid", "intern", "fresher", "lead",
        "principal", "staff", "developer", "engineer", "specialist", "and",
        "the", "for", "of", "in", "at", "with", "nhân", "viên", "chuyên",
        "lập", "trình", "kỹ", "sư",
    }
)


# --------------------------------------------------------------------------
# Tools bound to the Reviewer LLM (class name = tool name).
# --------------------------------------------------------------------------
class InspectMatch(BaseModel):
    """Read the requirement-by-requirement evidence of one matched job before
    judging whether its score is right."""

    job_ref: str = Field(
        min_length=2, max_length=5, description="A matched job, e.g. J2."
    )


class InspectJob(BaseModel):
    """Read one job's details (skills, parsed requirements, data problems and
    the start of its description) to judge whether it fits the request."""

    job_ref: str = Field(min_length=2, max_length=5, description="e.g. J3.")


class CheckRequestFit(BaseModel):
    """Count how many found jobs share the requested role or at least two of
    the candidate's core skills, to judge whether the search fits."""

    note: str = Field(
        default="", max_length=200, description="Optional: what you want to verify."
    )


class InspectCoverLetter(BaseModel):
    """Read the cover letter, the CV evidence it cites and its warnings."""

    note: str = Field(
        default="", max_length=200, description="Optional: what you want to verify."
    )


class AskCVAgent(BaseModel):
    """Ask the CV Agent whether the CV supports something you doubt: a
    requirement a match counted as missing, or a detail of the cover letter.
    One question per review."""

    question: str = Field(
        min_length=1,
        max_length=300,
        description="Vietnamese question for the CV Agent.",
    )
    terms: list[str] = Field(
        min_length=1,
        max_length=4,
        description="Skills or terms to look for in the CV, e.g. ['Docker'].",
    )


class ApproveRecommendation(BaseModel):
    """The results are good enough: continue to the final recommendation."""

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


class AskUserToClarify(BaseModel):
    """Show the results as they are and ask the user one question, because
    they are weak and no agent can improve them without the user (another
    location or role, a missing CV section, a detail to confirm). Ends your
    review."""

    question: str = Field(
        min_length=1,
        max_length=600,
        description=(
            "One short, concrete Vietnamese question to the user ('bạn'), "
            "offering the options that would improve the results."
        ),
    )
    reason: str = Field(
        min_length=1,
        max_length=400,
        description="Vietnamese: why the results are weak.",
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


# --------------------------------------------------------------------------
# Automatic checks
# --------------------------------------------------------------------------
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


def best_match(view: ReviewerView) -> JobMatchOutcome | None:
    """The matched job with the highest score."""
    return max(
        (
            outcome
            for outcome in view.outcomes
            if outcome.status == MatchOutcomeStatus.SUCCESS
            and outcome.match is not None
        ),
        key=lambda outcome: outcome.match.overall_score,  # type: ignore[union-attr]
        default=None,
    )


def weak_signals(view: ReviewerView, issues: Sequence[ReviewIssue]) -> list[str]:
    """Why the results are weak: the problems the checks found, and a best
    match that fits poorly (a correct score, but a poor result for the user)."""
    signals = [issue.message for issue in issues]
    best = best_match(view)
    if (
        view.planned(PipelineAgent.MATCHING)
        and best is not None
        and best.match is not None
        and best.match.overall_score < WEAK_FIT
    ):
        signals.append(
            f"Công việc phù hợp nhất chỉ đạt {best.match.overall_score:.0f}/100."
        )
    return list(dict.fromkeys(signals))


def rule_user_question(view: ReviewerView, issues: Sequence[ReviewIssue]) -> str | None:
    """The one question that lets the user improve weak results, upstream
    problems first; None when the results are not weak."""
    codes = {issue.code: issue for issue in issues}
    refs = {job_id: ref for ref, job_id in job_refs(view.parsed_jobs).items()}

    if "cv_missing_sections" in codes and view.completeness is not None:
        sections = ", ".join(
            CV_SECTION_GAP_LABELS[gap] for gap in view.completeness.missing_sections
        )
        return (
            f"CV của bạn chưa có phần {sections}, nên kết quả có thể chưa chính "
            "xác. Bạn có thể bổ sung phần này rồi gửi lại CV, hoặc kể ngắn gọn "
            "cho mình ngay trong tin nhắn không?"
        )
    if "no_jobs_found" in codes or "too_few_usable_jds" in codes:
        query = view.search_rounds[-1].query if view.search_rounds else None
        topic = f' cho "{query}"' if query else ""
        return (
            f"Mình chưa tìm được đủ tin tuyển dụng có mô tả rõ ràng{topic}. Bạn "
            "có muốn mở rộng tiêu chí không, ví dụ thêm địa điểm khác, nhận việc "
            "remote, hoặc một vị trí gần với vị trí này?"
        )
    best = best_match(view)
    if (
        view.planned(PipelineAgent.MATCHING)
        and best is not None
        and best.match is not None
        and best.match.overall_score < WEAK_FIT
    ):
        gaps = "; ".join(best.match.gaps[:2])
        role = (
            view.candidate.target_roles[0]
            if view.candidate is not None and view.candidate.target_roles
            else None
        )
        return (
            "Các việc tìm được mới phù hợp ở mức thấp (cao nhất "
            f"{best.match.overall_score:.0f}/100"
            + (f", còn thiếu: {gaps}" if gaps else "")
            + "). Bạn muốn mình tìm các vị trí sát với kinh nghiệm hiện có hơn"
            + (f" (ví dụ {role})" if role else "")
            + ", hay giữ hướng này và tập trung bổ sung các kỹ năng còn thiếu?"
        )[:600]
    if "cover_letter_ungrounded" in codes and view.cover_letter is not None:
        details = "; ".join(view.cover_letter.grounding_warnings[:2])[:240]
        return (
            f"Thư ứng tuyển còn chi tiết mình chưa thấy trong CV ({details}). "
            "Chi tiết này có đúng không, hay mình bỏ nó khỏi thư?"
        )
    for code in ("match_failed", "score_evidence_mismatch"):
        if code in codes:
            names = ", ".join(
                refs[job_id] for job_id in codes[code].job_ids[:4] if job_id in refs
            )
            return (
                "Một số kết quả so khớp chưa ổn định"
                + (f" ({names})" if names else "")
                + ". Bạn có muốn mình chấm lại các việc này không?"
            )
    return None


# --------------------------------------------------------------------------
# What the Reviewer can look at during its turn
# --------------------------------------------------------------------------
def _title_words(text: str) -> set[str]:
    return {
        word
        for word in re.findall(r"[\w+#]+", text.casefold())
        if len(word) >= 2 and word not in GENERIC_TITLE_WORDS
    }


class _ReviewTools:
    """The Reviewer's actions for one turn, and what it has looked at."""

    def __init__(
        self,
        view: ReviewerView,
        *,
        refs: Mapping[str, str],
        issues: Sequence[ReviewIssue],
        allowed: Sequence[ReviewTarget],
        weak: Sequence[str],
        ask_cv: AskCV | None,
    ) -> None:
        self.view = view
        self.refs = dict(refs)
        self.ref_by_id = {job_id: ref for ref, job_id in refs.items()}
        self.jobs_by_id = {job.job.job_id: job for job in view.parsed_jobs}
        self.matched = {
            self.ref_by_id[outcome.job_id]: outcome
            for outcome in view.outcomes
            if outcome.status == MatchOutcomeStatus.SUCCESS
            and outcome.match is not None
            and outcome.job_id in self.ref_by_id
        }
        self.issues = list(issues)
        self.allowed = list(allowed)
        self.weak = list(weak)
        self.ask_cv = ask_cv
        self.looked: set[str] = set()
        self.asked = False
        # What each look showed, for the message log.
        self.checks: list[str] = []

    # -- availability ----------------------------------------------------
    def specs(self) -> list[ToolSpec]:
        specs: list[ToolSpec] = []
        if any(f"match:{ref}" not in self.looked for ref in self.matched):
            specs.append(ToolSpec(InspectMatch, self.inspect_match))
        if any(f"job:{ref}" not in self.looked for ref in self.refs):
            specs.append(ToolSpec(InspectJob, self.inspect_job))
        if (
            self.view.planned(PipelineAgent.JOB_SEARCH)
            and self.view.searched_jobs
            and "fit" not in self.looked
        ):
            specs.append(ToolSpec(CheckRequestFit, self.check_request_fit))
        if self.view.cover_letter is not None and "letter" not in self.looked:
            specs.append(ToolSpec(InspectCoverLetter, self.inspect_letter))
        if self.ask_cv is not None and not self.asked and self._something_to_verify():
            specs.append(ToolSpec(AskCVAgent, self.ask_cv_agent))
        if self.allowed:
            specs.append(ToolSpec(RequestRevision, check=self.check_revision))
        if self.weak:
            specs.append(ToolSpec(AskUserToClarify))
        specs.append(ToolSpec(ApproveRecommendation))
        return specs

    def _something_to_verify(self) -> bool:
        if self.view.cover_letter is not None:
            return True
        return any(
            item.status == MatchStatus.MISSING
            for outcome in self.matched.values()
            if outcome.match is not None
            for item in outcome.match.evidence
        )

    # -- looks -----------------------------------------------------------
    def _look(self, key: str, label: str) -> None:
        if key in self.looked:
            raise ActionRejected(f"{label} was already inspected in this review")
        self.looked.add(key)

    async def inspect_match(self, action: InspectMatch) -> str:
        ref = action.job_ref.strip().upper()
        outcome = self.matched.get(ref)
        if outcome is None or outcome.match is None:
            raise ActionRejected(f"{action.job_ref} is not one of the matched jobs")
        self._look(f"match:{ref}", ref)
        match = outcome.match
        job = self.jobs_by_id.get(outcome.job_id)
        mandatory = (
            {req.requirement_id for req in job.requirements if req.mandatory}
            if job is not None
            else set()
        )
        total, matched, partial, missing = requirement_counts(match)
        title = job.job.title if job is not None else outcome.job_id[:12]
        lines = [
            f"{ref} {title}: score {match.overall_score:.0f}, confidence "
            f"{match.confidence:.2f}; {matched} matched, {partial} partial, "
            f"{missing} missing of {total} requirements."
        ]
        for item in match.evidence[:12]:
            flag = ", mandatory" if item.requirement_id in mandatory else ""
            evidence = "; ".join(item.cv_evidence[:2])[:160] or "no CV evidence"
            lines.append(
                f"- [{item.status.value}{flag}] {item.requirement[:100]} -> {evidence}"
            )
        note = match_inconsistency(match)
        lines.append(f"Automatic check: {note or 'score agrees with the evidence'}")
        self.checks.append(
            f"Xem so khớp {ref}: {match.overall_score:.0f}/100, "
            f"{matched}/{total} yêu cầu đáp ứng."
        )
        return "\n".join(lines)

    async def inspect_job(self, action: InspectJob) -> str:
        ref = action.job_ref.strip().upper()
        job_id = self.refs.get(ref)
        if job_id is None or job_id not in self.jobs_by_id:
            raise ActionRejected(f"{action.job_ref} is not one of the listed jobs")
        self._look(f"job:{ref}", ref)
        parsed = self.jobs_by_id[job_id]
        job = parsed.job
        details = " | ".join(
            part
            for part in (
                job.company,
                job.location,
                job.seniority_level.value,
                job.work_mode.value,
                "named by the user" if job.origin != "search" else "found by search",
            )
            if part
        )
        requirements = "; ".join(
            ("*" if req.mandatory else "") + req.text[:80]
            for req in parsed.requirements[:8]
        )
        problems = "; ".join(parsed.quality.issues) or "too little data"
        quality = "sufficient"
        if not parsed.quality.is_sufficient:
            quality = f"insufficient: {problems}"
        self.checks.append(f"Xem tin {ref}: {job.title} ({quality}).")
        return "\n".join(
            [
                f"{ref} {job.title} | {details}",
                f"Skills: {', '.join(job.skills[:12]) or 'none listed'}",
                f"Requirements ({len(parsed.requirements)}, * = mandatory): "
                f"{requirements or 'none parsed'}",
                f"Data: {quality}",
                f"Description: {job.description[:400]}",
            ]
        )

    async def check_request_fit(self, action: CheckRequestFit) -> str:
        self._look("fit", "The request fit")
        candidate = self.view.candidate
        roles = [
            *(candidate.target_roles if candidate is not None else []),
            *(item.query for item in self.view.search_rounds[-1:]),
        ]
        role_words: set[str] = set()
        for role in roles:
            role_words |= _title_words(role)
        skills = {
            skill.casefold(): skill
            for skill in (candidate.core_skills if candidate is not None else [])
        }
        searched = self.view.searched_jobs[:10]
        lines: list[str] = []
        fitting = 0
        for job in searched:
            ref = self.ref_by_id.get(job.job.job_id, "?")
            hits = sorted(role_words & _title_words(job.job.title))
            shared = list(
                dict.fromkeys(
                    skills[skill.casefold()]
                    for skill in job.job.skills
                    if skill.casefold() in skills
                )
            )
            fitting += bool(hits) or len(shared) >= 2
            lines.append(
                f"{ref} {job.job.title}: role words {', '.join(hits) or 'none'}; "
                f"{len(shared)} core skills ({', '.join(shared[:4]) or '-'})"
            )
        summary = (
            f"{fitting}/{len(searched)} found jobs share the requested role or at "
            "least two core skills."
        )
        self.checks.append(
            f"Kiểm tra độ khớp yêu cầu: {fitting}/{len(searched)} tin đúng vị trí "
            "hoặc kỹ năng."
        )
        return "\n".join([summary, *lines])

    async def inspect_letter(self, action: InspectCoverLetter) -> str:
        self._look("letter", "The cover letter")
        letter = self.view.cover_letter
        if letter is None:
            raise ActionRejected("there is no cover letter")
        self.checks.append(
            f"Đọc thư ứng tuyển ({letter.word_count} từ, "
            f"{len(letter.grounding_warnings)} cảnh báo)."
        )
        return "\n".join(
            [
                f"{letter.word_count} words. CV evidence cited: "
                f"{'; '.join(letter.cv_evidence_used[:5]) or 'none'}.",
                "Grounding warnings: "
                f"{'; '.join(letter.grounding_warnings[:3]) or 'none'}.",
                f"Text: {letter.full_text[:1_200]}",
            ]
        )

    async def ask_cv_agent(self, action: AskCVAgent) -> str:
        if self.ask_cv is None or self.asked:
            raise ActionRejected("no more questions to the CV Agent in this review")
        self.asked = True
        terms = [term.strip() for term in action.terms if term.strip()]
        if not terms:
            raise ActionRejected("give at least one term to look for")
        answer, _profile = await self.ask_cv(action.question, terms)
        self.checks.append(
            f"Hỏi CV Agent về {', '.join(terms)}: "
            + ("có bằng chứng." if answer.found else "không tìm thấy.")
        )
        evidence = "; ".join(answer.evidence[:3])
        return (
            f"CV Agent: {'found' if answer.found else 'not found'}. {answer.answer}"
            + (f" Evidence: {evidence}" if evidence else "")
        )

    # -- the decision ----------------------------------------------------
    def check_revision(self, action: RequestRevision) -> None:
        if action.target not in self.allowed:
            allowed = ", ".join(target.value for target in self.allowed) or "none"
            raise ActionRejected(
                f"{action.target.value} cannot be sent back now (allowed: {allowed})"
            )
        if action.target == ReviewTarget.MATCHING and not self.revision_job_ids(action):
            raise ActionRejected(
                "name the matched jobs to evaluate again in job_refs, e.g. J2"
            )

    def revision_job_ids(self, action: RequestRevision) -> list[str]:
        if action.target != ReviewTarget.MATCHING:
            return []
        named = [
            self.matched[ref].job_id
            for ref in (item.strip().upper() for item in action.job_refs)
            if ref in self.matched
        ]
        if named:
            return list(dict.fromkeys(named))
        return list(
            dict.fromkeys(
                job_id
                for issue in self.issues
                if issue.target == ReviewTarget.MATCHING
                for job_id in issue.job_ids
            )
        )


# --------------------------------------------------------------------------
# Agent
# --------------------------------------------------------------------------
class ReviewerAgent:
    def __init__(
        self,
        *,
        llm: BaseChatModel | None = None,
        mode: ReviewerMode = "llm_always",
        timeout_seconds: float = 60.0,
        max_steps: int = 4,
    ) -> None:
        if max_steps < 1:
            raise ValueError("max_steps must be at least 1.")
        self._llm = llm
        self._mode: ReviewerMode = mode if llm is not None else "rules"
        self._timeout_seconds = timeout_seconds
        self._max_steps = max_steps

    @property
    def mode(self) -> ReviewerMode:
        return self._mode

    async def review(
        self, view: ReviewerView, *, ask_cv: AskCV | None = None
    ) -> ReviewDecision:
        issues = find_issues(view)
        weak = weak_signals(view, issues)
        refs = job_refs(view.parsed_jobs)
        allowed = self._allowed_targets(view, issues)
        default = self._rule_decision(view, issues, allowed, weak)
        tools = _ReviewTools(
            view, refs=refs, issues=issues, allowed=allowed, weak=weak, ask_cv=ask_cv
        )

        def policy(available, steps):
            return rule_action(default, refs, {spec.name for spec in available})

        outcome = await run_tool_loop(
            llm=self._llm if self._should_consult(issues, allowed, weak) else None,
            system_prompt=REVIEWER_SYSTEM_PROMPT,
            task=build_review_prompt(view, issues, allowed, refs, default, weak),
            tools=tools.specs,
            policy=policy,
            max_steps=self._max_steps,
            timeout_seconds=self._timeout_seconds,
            agent_name=PipelineAgent.REVIEWER.value,
        )
        decision = self._decision(outcome, view, issues, tools, default)
        return decision.model_copy(
            update={"checks": tools.checks, "trace": outcome.trace()}
        )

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
        self,
        issues: Sequence[ReviewIssue],
        allowed: Sequence[ReviewTarget],
        weak: Sequence[str],
    ) -> bool:
        if self._llm is None or self._mode == "rules":
            return False
        if self._mode == "llm_always":
            return True
        return bool(weak) or any(issue.target in allowed for issue in issues)

    @staticmethod
    def _rule_decision(
        view: ReviewerView,
        issues: Sequence[ReviewIssue],
        allowed: Sequence[ReviewTarget],
        weak: Sequence[str],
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

        question = rule_user_question(view, issues) if weak else None
        if not issues and question is None:
            reason = "Mọi kiểm tra chất lượng đều đạt."
        elif question is not None:
            reason = (
                "Kết quả còn yếu và không còn lượt sửa phù hợp: "
                + " ".join(weak)
            )[:1_000]
        else:
            reason = "Không còn lượt sửa phù hợp; chấp nhận kết quả hiện có kèm lưu ý."
        return ReviewDecision(
            round=view.round,
            approved=True,
            reason=reason,
            issues=list(issues),
            user_question=question,
            source=DecisionSource.POLICY,
        )

    @staticmethod
    def _decision(
        outcome: LoopOutcome,
        view: ReviewerView,
        issues: Sequence[ReviewIssue],
        tools: _ReviewTools,
        default: ReviewDecision,
    ) -> ReviewDecision:
        # The rules decided (no LLM, or it failed): their decision stands.
        if outcome.source != DecisionSource.LLM and outcome.action == action_name(
            default
        ):
            return default.model_copy(update={"source": outcome.source})

        args = outcome.args
        if isinstance(args, RequestRevision):
            query = (args.search_query or "").strip() or None
            return ReviewDecision(
                round=view.round,
                approved=False,
                target=args.target,
                reason=args.reason,
                issues=list(issues),
                job_ids=tools.revision_job_ids(args),
                search_query=query if args.target == ReviewTarget.JOB_SEARCH else None,
                source=outcome.source,
            )
        if isinstance(args, AskUserToClarify):
            return ReviewDecision(
                round=view.round,
                approved=True,
                reason=args.reason,
                issues=list(issues),
                user_question=args.question.strip(),
                source=outcome.source,
            )
        return ReviewDecision(
            round=view.round,
            approved=True,
            reason=args.reason,
            issues=list(issues),
            source=outcome.source,
        )


def action_name(decision: ReviewDecision) -> str:
    """The tool that carries out ``decision``."""
    if not decision.approved and decision.target is not None:
        return RequestRevision.__name__
    if decision.user_question:
        return AskUserToClarify.__name__
    return ApproveRecommendation.__name__


def rule_action(
    default: ReviewDecision, refs: Mapping[str, str], available: set[str]
) -> tuple[str, BaseModel]:
    """The rules' decision as a tool call (the loop's policy)."""
    name = action_name(default)
    if name == RequestRevision.__name__ and name in available:
        assert default.target is not None
        ref_by_id = {job_id: ref for ref, job_id in refs.items()}
        return name, RequestRevision(
            target=default.target,
            reason=default.reason[:600],
            job_refs=[
                ref_by_id[job_id] for job_id in default.job_ids if job_id in ref_by_id
            ][:10],
            search_query=default.search_query,
        )
    if name == AskUserToClarify.__name__ and name in available:
        assert default.user_question is not None
        return name, AskUserToClarify(
            question=default.user_question[:600], reason=default.reason[:400]
        )
    return ApproveRecommendation.__name__, ApproveRecommendation(
        reason=default.reason[:400]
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
    weak: Sequence[str] = (),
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
        or "- RequestRevision: not available (no retry left for any target "
        "with a problem)"
    )
    ask_user_text = (
        "- AskUserToClarify (the results are weak)"
        if weak
        else "- AskUserToClarify: not available (the results are not weak)"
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
    default_text = action_name(default)
    if default.target is not None and not default.approved:
        default_text = f'RequestRevision(target="{default.target.value}")'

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
        weak="\n".join(f"- {item}" for item in weak) or "none",
        allowed=allowed_text,
        ask_user=ask_user_text,
        default=default_text,
    )

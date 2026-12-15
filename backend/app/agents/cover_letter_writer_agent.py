"""Cover Letter Writer Agent: a letter that only claims what the CV shows.

Goal: a cover letter for the chosen job whose every claim the CV supports.

Its turn:
    draft the letter (tool: CoverLetterDrafter, with the grounding check)
    -> observe the grounding warnings and the claims the user wants added
    -> decide (LLM):
         AskCVAgent(claim, terms)   query the CV Agent: does the CV support
                                    this claim?
         ReviseLetter(instructions) draft again: drop unsupported claims,
                                    use the verified evidence, apply the
                                    user's or the Reviewer's request
         FinishLetter               keep the letter
    -> observe -> decide again (bounded).

A claim the user asks for ("thêm là tôi có kinh nghiệm Kubernetes") goes into
the letter only when the CV Agent finds evidence for it; otherwise the agent
refuses it and says why.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import BaseModel, Field

from app.agents.base import ActionRejected, LoopOutcome, ToolSpec, run_tool_loop
from app.core.exceptions import AppException
from app.prompts.cover_letter_writer_agent import (
    COVER_LETTER_SYSTEM_PROMPT,
    COVER_LETTER_TASK_TEMPLATE,
)
from app.schemas.cover_letter import CoverLetterInput, CoverLetterResult
from app.schemas.cv_profile import CVProfile
from app.schemas.recommendation import (
    CritiqueAspect,
    CritiqueResponse,
    CritiqueVerdict,
    CVEvidenceAnswer,
    JobPosting,
    PipelineAgent,
)
from app.tools.cv_search import fold

logger = logging.getLogger(__name__)


class CoverLetterGenerator(Protocol):
    async def generate(self, letter_input: CoverLetterInput) -> CoverLetterResult: ...


AskCV = Callable[[str, list[str]], Awaitable[tuple[CVEvidenceAnswer, CVProfile]]]


class AskCVAgent(BaseModel):
    """Ask the CV Agent whether the CV supports a claim (one the grounding
    check flagged, or one the user wants in the letter)."""

    claim: str = Field(min_length=1, max_length=300)
    terms: list[str] = Field(
        min_length=1,
        max_length=4,
        description="Short words to search for in the CV, e.g. a skill or project name.",
    )


class ReviseLetter(BaseModel):
    """Write the letter again with these instructions."""

    instructions: str = Field(
        min_length=1,
        max_length=800,
        description=(
            "Vietnamese instructions for the drafter: which claims to remove, "
            "which verified evidence to use, what the user or Reviewer asked."
        ),
    )


class FinishLetter(BaseModel):
    """Keep the current letter and end your turn."""

    reason: str = Field(min_length=1, max_length=300)
    critique_verdict: CritiqueVerdict | None = Field(
        default=None,
        description="Only when the user disputed the earlier letter.",
    )
    critique_reply: str | None = Field(
        default=None,
        max_length=800,
        description="Only when the user disputed the earlier letter: Vietnamese reply.",
    )


@dataclass
class LetterContext:
    cv_profile: CVProfile
    job: JobPosting | None
    request: str
    feedback: str | None = None
    critique: str | None = None
    claimed_skills: Sequence[str] = ()


@dataclass
class ClaimCheck:
    claim: str
    found: bool
    evidence: list[str]


@dataclass
class LetterRun:
    letter: CoverLetterResult | None = None
    error: str | None = None
    drafts: int = 0
    checks: list[ClaimCheck] = field(default_factory=list)
    revisions: list[str] = field(default_factory=list)
    critique: CritiqueResponse | None = None
    profile: CVProfile | None = None
    outcome: LoopOutcome | None = None


def flagged_claims(letter: CoverLetterResult | None) -> list[str]:
    prefix = "Claim not found in the CV and removed from the evidence: "
    if letter is None:
        return []
    return [
        warning[len(prefix):]
        for warning in letter.grounding_warnings
        if warning.startswith(prefix)
    ]


class CoverLetterWriterAgent:
    def __init__(
        self,
        *,
        drafter: CoverLetterGenerator | None,
        llm: BaseChatModel | None = None,
        max_questions: int = 2,
        max_revisions: int = 1,
        max_steps: int = 4,
        timeout_seconds: float = 60.0,
    ) -> None:
        self._drafter = drafter
        self._llm = llm
        self._max_questions = max_questions
        self._max_revisions = max_revisions
        self._max_steps = max_steps
        self._timeout_seconds = timeout_seconds

    async def run(self, ctx: LetterContext, *, ask_cv: AskCV | None) -> LetterRun:
        run = LetterRun(profile=ctx.cv_profile)
        if ctx.job is None:
            run.error = "NO_TARGET_JOB"
            return run
        if self._drafter is None:
            run.error = "NOT_CONFIGURED"
            return run

        base_request = ctx.request or "Viết thư ứng tuyển cho công việc này."
        notes: list[str] = []
        if ctx.feedback:
            notes.append(f"Yêu cầu chỉnh sửa từ Reviewer: {ctx.feedback}")
        if ctx.critique:
            notes.append(f"Người dùng phản biện thư trước: {ctx.critique}")
            if ctx.claimed_skills:
                notes.append(
                    "Chỉ thêm các kỹ năng người dùng nêu khi CV có bằng chứng; "
                    "không tự thêm kỹ năng CV không có."
                )
        await self._draft(ctx, run, base_request, notes)
        if run.letter is None:
            return run

        async def ask(action: AskCVAgent) -> str:
            if ask_cv is None or len(run.checks) >= self._max_questions:
                raise ActionRejected("no more questions to the CV Agent this turn")
            if any(fold(check.claim) == fold(action.claim) for check in run.checks):
                raise ActionRejected("this claim was already checked")
            answer, profile = await ask_cv(
                f"CV có bằng chứng cho nội dung này không: {action.claim}",
                list(action.terms),
            )
            run.profile = profile
            run.checks.append(
                ClaimCheck(claim=action.claim, found=answer.found, evidence=list(answer.evidence))
            )
            if answer.found:
                return f"CV Agent xác nhận: {'; '.join(answer.evidence[:2])}"
            return f"CV Agent không tìm thấy bằng chứng cho: {action.claim}"

        async def revise(action: ReviseLetter) -> str:
            if len(run.revisions) >= self._max_revisions:
                raise ActionRejected("the letter was already revised this turn")
            run.revisions.append(action.instructions)
            previous = run.letter
            await self._draft(ctx, run, base_request, [*notes, action.instructions])
            if run.letter is None:
                run.letter = previous
                run.error = None
                return "Viết lại thất bại; giữ bản trước."
            warnings = run.letter.grounding_warnings
            return (
                f"Đã viết lại ({run.letter.word_count} từ); "
                + (
                    f"còn {len(warnings)} cảnh báo: {'; '.join(warnings[:2])}"
                    if warnings
                    else "không còn cảnh báo bám CV."
                )
            )

        def tools() -> list[ToolSpec]:
            specs: list[ToolSpec] = []
            if ask_cv is not None and len(run.checks) < self._max_questions:
                specs.append(ToolSpec(AskCVAgent, ask))
            if len(run.revisions) < self._max_revisions:
                specs.append(ToolSpec(ReviseLetter, revise))
            specs.append(ToolSpec(FinishLetter))
            return specs

        def policy(available, steps):
            return self._policy(ctx, run, {spec.name for spec in available})

        run.outcome = await run_tool_loop(
            llm=self._llm,
            system_prompt=COVER_LETTER_SYSTEM_PROMPT,
            task=self._task(ctx, run),
            tools=tools,
            policy=policy,
            max_steps=self._max_steps,
            timeout_seconds=self._timeout_seconds,
            agent_name=PipelineAgent.COVER_LETTER_WRITER.value,
        )
        if ctx.critique:
            run.critique = self._critique_response(ctx, run, run.outcome)
        return run

    async def _draft(
        self, ctx: LetterContext, run: LetterRun, request: str, notes: Sequence[str]
    ) -> None:
        assert self._drafter is not None and ctx.job is not None
        text = "\n\n".join([request, *notes])[:2_000]
        run.drafts += 1
        try:
            run.letter = await self._drafter.generate(
                CoverLetterInput(
                    user_request=text,
                    cv_profile=run.profile or ctx.cv_profile,
                    job=ctx.job.to_match_target(),
                )
            )
            run.error = None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code = exc.code if isinstance(exc, AppException) else type(exc).__name__
            run.letter = None
            run.error = str(code)[:100]
            logger.warning(
                "Cover letter draft failed", extra={"error_type": type(exc).__name__}
            )

    def _policy(
        self, ctx: LetterContext, run: LetterRun, names: set[str]
    ) -> tuple[str, BaseModel]:
        checked = {fold(check.claim) for check in run.checks}
        # 1. A skill the user wants in the letter: verify it first.
        if "AskCVAgent" in names:
            for skill in ctx.claimed_skills:
                if fold(skill) not in checked:
                    return "AskCVAgent", AskCVAgent(claim=skill, terms=[skill])
        # 2. Revise once: drop unsupported claims, use verified evidence.
        if "ReviseLetter" in names:
            instructions = self._revision_instructions(ctx, run)
            if instructions:
                return "ReviseLetter", ReviseLetter(instructions=instructions)
        return "FinishLetter", FinishLetter(reason="Giữ thư hiện tại.")

    @staticmethod
    def _revision_instructions(ctx: LetterContext, run: LetterRun) -> str | None:
        parts: list[str] = []
        flagged = flagged_claims(run.letter)
        if run.letter is not None and run.letter.grounding_warnings:
            parts.append(
                "Bỏ các chi tiết CV không có: "
                + "; ".join(flagged or run.letter.grounding_warnings[:3])
            )
        verified = [check for check in run.checks if check.found]
        refused = [check for check in run.checks if not check.found]
        if verified:
            parts.append(
                "Dùng các bằng chứng đã được CV Agent xác nhận: "
                + "; ".join(
                    f"{check.claim} ({'; '.join(check.evidence[:1])})" for check in verified
                )
            )
        if refused:
            parts.append(
                "Không nhắc tới (CV không có bằng chứng): "
                + ", ".join(check.claim for check in refused)
            )
        if not parts:
            return None
        return ". ".join(parts)[:800]

    def _task(self, ctx: LetterContext, run: LetterRun) -> str:
        letter = run.letter
        assert letter is not None and ctx.job is not None
        return COVER_LETTER_TASK_TEMPLATE.format(
            job=f"{ctx.job.title} | {ctx.job.company or '-'}",
            request=ctx.request[:500] or "(none)",
            letter=letter.full_text[:2_500],
            evidence="; ".join(letter.cv_evidence_used[:6]) or "(none)",
            warnings="; ".join(letter.grounding_warnings[:5]) or "(none)",
            feedback=ctx.feedback or "(none)",
            critique=ctx.critique or "(none)",
            claimed=", ".join(ctx.claimed_skills) or "(none)",
            questions=self._max_questions,
            revisions=self._max_revisions,
        )

    @staticmethod
    def _critique_response(
        ctx: LetterContext, run: LetterRun, outcome: LoopOutcome
    ) -> CritiqueResponse:
        def response(verdict: CritiqueVerdict, reply: str, evidence: Sequence[str] = ()):
            return CritiqueResponse(
                agent=PipelineAgent.COVER_LETTER_WRITER,
                aspect=CritiqueAspect.COVER_LETTER,
                verdict=verdict,
                reply=reply[:1_000],
                evidence=list(evidence)[:6],
            )

        if run.letter is None:
            return response(
                CritiqueVerdict.REJECTED,
                "Lần này mình chưa viết lại được thư, bạn thử gửi lại sau nhé.",
            )
        args = outcome.args
        if (
            isinstance(args, FinishLetter)
            and args.critique_verdict is not None
            and args.critique_reply
        ):
            evidence = [e for check in run.checks if check.found for e in check.evidence]
            return response(args.critique_verdict, args.critique_reply, evidence)

        claims = {fold(skill) for skill in ctx.claimed_skills}
        checks = [check for check in run.checks if fold(check.claim) in claims]
        found = [check for check in checks if check.found]
        refused = [check for check in checks if not check.found]
        evidence = [e for check in found for e in check.evidence]
        if found and not refused:
            return response(
                CritiqueVerdict.ACCEPTED,
                "Mình đã viết lại thư và thêm "
                + ", ".join(check.claim for check in found)
                + " vì CV có bằng chứng.",
                evidence,
            )
        if refused:
            verdict = CritiqueVerdict.PARTIAL if found else CritiqueVerdict.REJECTED
            reply = (
                ("Mình đã thêm " + ", ".join(c.claim for c in found) + ". " if found else "")
                + "Mình không thêm "
                + ", ".join(check.claim for check in refused)
                + " vì CV không có bằng chứng; thư ứng tuyển chỉ nên nêu những gì "
                "nhà tuyển dụng có thể kiểm chứng trong CV. Nếu bạn có kinh nghiệm "
                "này, hãy bổ sung vào CV trước."
            )
            return response(verdict, reply, evidence)
        return response(
            CritiqueVerdict.ACCEPTED,
            "Mình đã viết lại thư theo góp ý của bạn, vẫn chỉ dùng thông tin có trong CV.",
        )

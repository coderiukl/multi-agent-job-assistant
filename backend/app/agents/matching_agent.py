"""Matching Agent: a fit evaluation the user can trust.

Goal: score the CV against each job from evidence, and make sure a low score
is not caused by evidence the scorer missed or by jobs that never fit.

Its turn:
    score the jobs that need it (tool: JobMatchScorer, concurrently)
    -> observe scores and the requirements counted as missing
    -> decide (LLM):
         AskCVAgent(job, requirement)  query the CV Agent; when it finds
                                       evidence the job is scored again
         RequestNewSearch(query)       feedback to the Job Search Agent: these
                                       jobs fit poorly, look for others
         FinishMatching                keep the results (and answer the
                                       user's critique, if any)
    -> observe -> decide again (bounded).

When the user disputes a score ("tôi có Docker mà"), the agent checks the
claim with the CV Agent and accepts it (score updated) or rejects it with
the evidence, instead of simply agreeing.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import BaseModel, Field

from app.agents.base import ActionRejected, LoopOutcome, ToolSpec, run_tool_loop
from app.core.exceptions import AppException
from app.prompts.matching_agent import (
    MATCHING_SYSTEM_PROMPT,
    MATCHING_TASK_TEMPLATE,
)
from app.schemas.cv_profile import CVProfile
from app.schemas.job_matching import (
    JobMatchingInput,
    JobMatchingResult,
    MatchDimension,
    MatchStatus,
)
from app.schemas.recommendation import (
    CritiqueAspect,
    CritiqueResponse,
    CritiqueVerdict,
    CVEvidenceAnswer,
    JobMatchOutcome,
    MatchOutcomeStatus,
    ParsedJob,
    PipelineAgent,
)

logger = logging.getLogger(__name__)

SCORE_CHANGE = 3.0
MAX_REQUIREMENT_CHARS = 80


class JobMatcher(Protocol):
    async def match(self, matching_input: JobMatchingInput) -> JobMatchingResult: ...


# Asks the CV Agent a question; returns its answer and the (maybe updated) CV.
AskCV = Callable[[str, list[str]], Awaitable[tuple[CVEvidenceAnswer, CVProfile]]]


# --------------------------------------------------------------------------
# Tools of the Matching Agent's LLM (class name = tool name)
# --------------------------------------------------------------------------
class AskCVAgent(BaseModel):
    """Ask the CV Agent whether the CV shows a requirement the scorer counted
    as missing. If it finds evidence, the job is scored again with it."""

    job_ref: str = Field(min_length=2, max_length=5, description="e.g. J2")
    requirement: str = Field(
        min_length=1,
        max_length=MAX_REQUIREMENT_CHARS,
        description="The skill or requirement to verify, e.g. Docker.",
    )
    question: str = Field(
        min_length=1,
        max_length=300,
        description="Vietnamese question for the CV Agent.",
    )


class RequestNewSearch(BaseModel):
    """Send feedback to the Job Search Agent: the evaluated jobs fit the CV
    poorly, search again for jobs closer to the profile. Ends your turn."""

    query: str = Field(
        min_length=1,
        max_length=200,
        description="A better search query: the role and the core skills the CV supports.",
    )
    reason: str = Field(
        min_length=1,
        max_length=500,
        description="Vietnamese: why the jobs did not fit (which requirements were missing).",
    )


class FinishMatching(BaseModel):
    """Keep the current results and end your turn."""

    reason: str = Field(min_length=1, max_length=300)
    critique_verdict: CritiqueVerdict | None = Field(
        default=None,
        description="Only when the user disputed a result: accepted, partial or rejected.",
    )
    critique_reply: str | None = Field(
        default=None,
        max_length=800,
        description="Only when the user disputed a result: Vietnamese reply citing the evidence.",
    )


# --------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------
@dataclass
class Verification:
    job_id: str
    requirement: str
    found: bool
    evidence: list[str]
    score_before: float | None
    score_after: float | None


@dataclass
class MatchingRun:
    outcomes: dict[str, JobMatchOutcome]
    scored: list[JobMatchOutcome] = field(default_factory=list)
    verifications: list[Verification] = field(default_factory=list)
    search_request: RequestNewSearch | None = None
    critique: CritiqueResponse | None = None
    profile: CVProfile | None = None
    outcome: LoopOutcome | None = None


@dataclass
class MatchingContext:
    """What the Matching Agent is given for one turn."""

    cv_profile: CVProfile
    parsed_jobs: Sequence[ParsedJob]
    outcomes: dict[str, JobMatchOutcome]
    targets: Sequence[ParsedJob]
    feedback: str | None = None
    critique: str | None = None
    claimed_skills: Sequence[str] = ()
    previous_scores: dict[str, float] = field(default_factory=dict)
    can_request_search: bool = False
    search_queries: Sequence[str] = ()
    used_queries: Sequence[str] = ()
    request: str = ""


def missing_requirements(
    match: JobMatchingResult, *, technical_only: bool = False
) -> list[str]:
    return [
        item.requirement
        for item in match.evidence
        if item.status in (MatchStatus.MISSING, MatchStatus.PARTIAL)
        and (not technical_only or item.dimension == MatchDimension.TECHNICAL_SKILLS)
        and len(item.requirement) <= MAX_REQUIREMENT_CHARS
    ]


class MatchingAgent:
    def __init__(
        self,
        *,
        scorer: JobMatcher,
        llm: BaseChatModel | None = None,
        low_fit_threshold: float = 60.0,
        max_verifications: int = 2,
        max_steps: int = 4,
        scoring_timeout_seconds: float = 180.0,
        decision_timeout_seconds: float = 60.0,
    ) -> None:
        self._scorer = scorer
        self._llm = llm
        self._low_fit_threshold = low_fit_threshold
        self._max_verifications = max_verifications
        self._max_steps = max_steps
        self._scoring_timeout_seconds = scoring_timeout_seconds
        self._decision_timeout_seconds = decision_timeout_seconds

    @property
    def low_fit_threshold(self) -> float:
        return self._low_fit_threshold

    async def run(self, ctx: MatchingContext, *, ask_cv: AskCV | None) -> MatchingRun:
        run = MatchingRun(outcomes=dict(ctx.outcomes), profile=ctx.cv_profile)
        parsed = {item.job.job_id: item for item in ctx.parsed_jobs}

        # Act first: score every job that needs it.
        note = ctx.feedback
        if ctx.critique:
            note = (
                f"{note}\n" if note else ""
            ) + f"Người dùng phản biện kết quả trước: {ctx.critique}"
        run.scored = await self.score(ctx.cv_profile, ctx.targets, feedback=note)
        self._store(run, run.scored, feedback=note, previous=ctx.previous_scores)

        refs = self._refs(run, parsed)
        verified: set[tuple[str, str]] = set()

        async def ask(action: AskCVAgent) -> str:
            job_id = refs.get(action.job_ref.strip().upper())
            if job_id is None:
                raise ActionRejected(f"{action.job_ref} is not one of the listed jobs")
            if ask_cv is None or len(run.verifications) >= self._max_verifications:
                raise ActionRejected("no more questions to the CV Agent this turn")
            key = (job_id, action.requirement.casefold())
            if key in verified:
                raise ActionRejected("this requirement was already verified")
            verified.add(key)
            answer, profile = await ask_cv(action.question, [action.requirement])
            run.profile = profile
            before = self._score(run, job_id)
            after = before
            if answer.found:
                feedback = (
                    f"CV Agent xác nhận CV có bằng chứng cho yêu cầu "
                    f"'{action.requirement}': {'; '.join(answer.evidence[:3])}. "
                    "Đánh giá lại yêu cầu này theo bằng chứng đó."
                )
                # The asked job, and up to two others that miss the same
                # requirement, are scored again with the evidence.
                affected = [job_id, *self._jobs_missing(run, refs, action.requirement, job_id)]
                for other in affected[1:]:
                    verified.add((other, action.requirement.casefold()))
                before_all = {
                    item: score
                    for item in affected
                    if (score := self._score(run, item)) is not None
                }
                rescored = await self.score(
                    profile, [parsed[item] for item in affected], feedback=feedback
                )
                self._store(
                    run,
                    rescored,
                    feedback=feedback,
                    evidence=answer.evidence,
                    previous=before_all,
                )
                after = self._score(run, job_id)
            run.verifications.append(
                Verification(
                    job_id=job_id,
                    requirement=action.requirement,
                    found=answer.found,
                    evidence=list(answer.evidence),
                    score_before=before,
                    score_after=after,
                )
            )
            if not answer.found:
                return f"{action.job_ref}: CV Agent không tìm thấy '{action.requirement}' trong CV. {answer.answer}"
            change = (
                f" Điểm {before:.0f} -> {after:.0f}."
                if before is not None and after is not None
                else ""
            )
            return (
                f"{action.job_ref}: CV Agent tìm thấy bằng chứng cho "
                f"'{action.requirement}': {'; '.join(answer.evidence[:2])}.{change}"
            )

        def tools() -> list[ToolSpec]:
            specs: list[ToolSpec] = []
            checked = {requirement for _, requirement in verified}
            unchecked_claims = any(
                skill.casefold() not in checked for skill in ctx.claimed_skills
            )
            if (
                ask_cv is not None
                and refs
                and len(run.verifications) < self._max_verifications
                and (unchecked_claims or self._open_requirements(run, refs, verified))
            ):
                specs.append(ToolSpec(AskCVAgent, ask))
            if self._may_request_search(ctx, run):
                specs.append(ToolSpec(RequestNewSearch))
            specs.append(ToolSpec(FinishMatching))
            return specs

        def policy(available, steps):
            return self._policy(ctx, run, refs, verified, {s.name for s in available})

        run.outcome = await run_tool_loop(
            llm=self._llm,
            system_prompt=MATCHING_SYSTEM_PROMPT,
            task=self._task(ctx, run, refs),
            tools=tools,
            policy=policy,
            max_steps=self._max_steps,
            timeout_seconds=self._decision_timeout_seconds,
            agent_name=PipelineAgent.MATCHING.value,
        )
        if run.outcome.action == "RequestNewSearch":
            run.search_request = run.outcome.args
        if ctx.critique:
            run.critique = self._critique_response(ctx, run, run.outcome)
        return run

    # ------------------------------------------------------------------
    # Scoring (tool)
    # ------------------------------------------------------------------
    async def score(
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
                return await self._scorer.match(  # type: ignore[call-arg]
                    matching_input, feedback=feedback
                )
            return await self._scorer.match(matching_input)

        tasks = {asyncio.create_task(match_one(item)): item for item in targets}
        done, pending = await asyncio.wait(tasks, timeout=self._scoring_timeout_seconds)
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
                    "A job could not be matched", extra={"error_type": type(exc).__name__}
                )
                code = exc.code if isinstance(exc, AppException) else type(exc).__name__
                outcomes.append(
                    JobMatchOutcome(
                        job_id=job_id,
                        status=MatchOutcomeStatus.FAILED,
                        error_code=str(code)[:100],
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

    @staticmethod
    def _store(
        run: MatchingRun,
        scored: Sequence[JobMatchOutcome],
        *,
        feedback: str | None,
        evidence: Sequence[str] = (),
        previous: dict[str, float] | None = None,
    ) -> None:
        for outcome in scored:
            earlier = run.outcomes.get(outcome.job_id)
            update: dict[str, Any] = {}
            if earlier is not None and feedback is not None:
                update["attempt"] = earlier.attempt + 1
                update["verified_evidence"] = list(
                    dict.fromkeys([*earlier.verified_evidence, *evidence])
                )
            elif evidence:
                update["verified_evidence"] = list(evidence)
            before = (previous or {}).get(outcome.job_id)
            if before is None and earlier is not None and earlier.match is not None:
                before = earlier.match.overall_score if feedback else None
            if before is not None:
                update["previous_score"] = before
            run.outcomes[outcome.job_id] = (
                outcome.model_copy(update=update) if update else outcome
            )

    @staticmethod
    def _score(run: MatchingRun, job_id: str) -> float | None:
        outcome = run.outcomes.get(job_id)
        return outcome.match.overall_score if outcome and outcome.match else None

    @staticmethod
    def _refs(run: MatchingRun, parsed: dict[str, ParsedJob]) -> dict[str, str]:
        """J1, J2... over the scored jobs, best first (what the LLM sees)."""
        scored = sorted(
            (
                outcome
                for outcome in run.outcomes.values()
                if outcome.match is not None and outcome.job_id in parsed
            ),
            key=lambda outcome: outcome.match.overall_score,  # type: ignore[union-attr]
            reverse=True,
        )
        return {f"J{index}": outcome.job_id for index, outcome in enumerate(scored, 1)}

    @staticmethod
    def _open_requirements(
        run: MatchingRun, refs: dict[str, str], verified: set[tuple[str, str]]
    ) -> bool:
        for job_id in refs.values():
            match = run.outcomes[job_id].match
            if match is None:
                continue
            for requirement in missing_requirements(match):
                if (job_id, requirement.casefold()) not in verified:
                    return True
        return False

    def _may_request_search(self, ctx: MatchingContext, run: MatchingRun) -> bool:
        if not ctx.can_request_search or ctx.critique:
            return False
        searched = [item for item in ctx.parsed_jobs if item.job.origin == "search"]
        return bool(searched) and bool(self._next_query(ctx))

    @staticmethod
    def _next_query(ctx: MatchingContext) -> str | None:
        used = {query.casefold() for query in ctx.used_queries}
        return next(
            (query for query in ctx.search_queries if query.casefold() not in used),
            None,
        )

    def _best_searched(self, ctx: MatchingContext, run: MatchingRun) -> float | None:
        searched = {item.job.job_id for item in ctx.parsed_jobs if item.job.origin == "search"}
        scores = [
            outcome.match.overall_score
            for job_id, outcome in run.outcomes.items()
            if job_id in searched and outcome.match is not None
        ]
        return max(scores) if scores else None

    # ------------------------------------------------------------------
    # Rules (no LLM, or the LLM failed)
    # ------------------------------------------------------------------
    def _policy(
        self,
        ctx: MatchingContext,
        run: MatchingRun,
        refs: dict[str, str],
        verified: set[tuple[str, str]],
        names: set[str],
    ) -> tuple[str, BaseModel]:
        ref_of = {job_id: ref for ref, job_id in refs.items()}
        if "AskCVAgent" in names:
            # 1. The user claims a skill the result missed: check it (once
            #    per skill, on a job that counted it as missing if any).
            checked = {requirement for _, requirement in verified}
            for skill in ctx.claimed_skills:
                if skill.casefold() in checked:
                    continue
                job_id = self._job_missing(run, refs, skill, verified) or next(
                    iter(refs.values()), None
                )
                if job_id is not None:
                    return "AskCVAgent", AskCVAgent(
                        job_ref=ref_of[job_id],
                        requirement=skill[:MAX_REQUIREMENT_CHARS],
                        question=f"Người dùng nói có {skill}. CV có bằng chứng về {skill} không?",
                    )
        best = self._best_searched(ctx, run)
        # 2. The jobs found fit poorly: ask Job Search for others.
        if "RequestNewSearch" in names and best is not None and best < self._low_fit_threshold:
            query = self._next_query(ctx) or ctx.search_queries[0]
            gaps = self._common_gaps(run)
            return "RequestNewSearch", RequestNewSearch(
                query=query,
                reason=(
                    f"Các việc tìm được phù hợp thấp (cao nhất {best:.0f}/100)"
                    + (f"; CV thiếu: {', '.join(gaps)}" if gaps else "")
                    + f". Hãy tìm việc sát hồ sơ hơn: {query}."
                )[:500],
            )
        # 3. The best job misses a technical requirement: make sure the scorer
        #    did not overlook it in the CV (once).
        if "AskCVAgent" in names and not ctx.claimed_skills and not run.verifications and refs:
            job_id = refs["J1"]
            match = run.outcomes[job_id].match
            missing = missing_requirements(match, technical_only=True) if match else []
            requirement = next(
                (item for item in missing if (job_id, item.casefold()) not in verified),
                None,
            )
            if requirement is not None:
                return "AskCVAgent", AskCVAgent(
                    job_ref="J1",
                    requirement=requirement,
                    question=f"CV có bằng chứng về '{requirement}' không?",
                )
        return "FinishMatching", FinishMatching(reason="Giữ kết quả so khớp hiện tại.")

    @staticmethod
    def _jobs_missing(
        run: MatchingRun, refs: dict[str, str], requirement: str, asked: str
    ) -> list[str]:
        key = requirement.casefold()
        found: list[str] = []
        for job_id in refs.values():
            match = run.outcomes[job_id].match
            if job_id == asked or match is None:
                continue
            if any(key in item.casefold() for item in missing_requirements(match)):
                found.append(job_id)
        return found[:2]

    @staticmethod
    def _job_missing(
        run: MatchingRun,
        refs: dict[str, str],
        skill: str,
        verified: set[tuple[str, str]],
    ) -> str | None:
        key = skill.casefold()
        for job_id in refs.values():
            match = run.outcomes[job_id].match
            if match is None or (job_id, key) in verified:
                continue
            if any(key in item.casefold() for item in missing_requirements(match)):
                return job_id
        return None

    @staticmethod
    def _common_gaps(run: MatchingRun) -> list[str]:
        counts: dict[str, int] = {}
        labels: dict[str, str] = {}
        for outcome in run.outcomes.values():
            if outcome.match is None:
                continue
            for item in missing_requirements(outcome.match, technical_only=True):
                counts[item.casefold()] = counts.get(item.casefold(), 0) + 1
                labels.setdefault(item.casefold(), item)
        top = sorted(counts, key=lambda key: counts[key], reverse=True)[:3]
        return [labels[key] for key in top]

    # ------------------------------------------------------------------
    def _task(self, ctx: MatchingContext, run: MatchingRun, refs: dict[str, str]) -> str:
        parsed = {item.job.job_id: item for item in ctx.parsed_jobs}
        lines = []
        for ref, job_id in refs.items():
            outcome = run.outcomes[job_id]
            match = outcome.match
            assert match is not None
            job = parsed[job_id].job
            missing = missing_requirements(match)[:5]
            lines.append(
                f"{ref} | {job.title} | {job.company or '-'} | "
                f"{'named by user' if job.origin != 'search' else 'found by search'} | "
                f"score={match.overall_score:.0f} | missing or partial: "
                f"{'; '.join(missing) or 'none'}"
            )
        failed = [o for o in run.outcomes.values() if o.status != MatchOutcomeStatus.SUCCESS]
        best = self._best_searched(ctx, run)
        return MATCHING_TASK_TEMPLATE.format(
            request=ctx.request[:500] or "(none)",
            jobs="\n".join(lines) or "(no job could be scored)",
            failed=len(failed),
            threshold=f"{self._low_fit_threshold:.0f}",
            best=f"{best:.0f}" if best is not None else "none",
            feedback=ctx.feedback or "(none)",
            critique=ctx.critique or "(none)",
            claimed=", ".join(ctx.claimed_skills) or "(none)",
            can_search="yes" if self._may_request_search(ctx, run) else "no",
            next_query=self._next_query(ctx) or "(none)",
            verifications=self._max_verifications,
        )

    def _critique_response(
        self, ctx: MatchingContext, run: MatchingRun, outcome: LoopOutcome
    ) -> CritiqueResponse:
        rule = self._rule_critique(ctx, run)
        args = outcome.args
        if (
            isinstance(args, FinishMatching)
            and args.critique_verdict is not None
            and args.critique_reply
        ):
            return rule.model_copy(
                update={"verdict": args.critique_verdict, "reply": args.critique_reply}
            )
        return rule

    def _rule_critique(self, ctx: MatchingContext, run: MatchingRun) -> CritiqueResponse:
        def aspect(verdict: CritiqueVerdict, reply: str, evidence: Sequence[str] = ()):
            return CritiqueResponse(
                agent=PipelineAgent.MATCHING,
                aspect=CritiqueAspect.JOB_FIT,
                verdict=verdict,
                reply=reply[:1_000],
                evidence=list(evidence)[:6],
            )

        found = [item for item in run.verifications if item.found]
        not_found = [item for item in run.verifications if not item.found]
        if found:
            raised = [
                item
                for item in found
                if item.score_before is not None
                and item.score_after is not None
                and item.score_after >= item.score_before + SCORE_CHANGE
            ]
            skills = ", ".join(dict.fromkeys(item.requirement for item in found))
            evidence = [e for item in found for e in item.evidence][:4]
            if raised:
                change = "; ".join(
                    f"{item.score_before:.0f} → {item.score_after:.0f}" for item in raised
                )
                return aspect(
                    CritiqueVerdict.ACCEPTED,
                    f"Bạn nói đúng: CV Agent tìm thấy bằng chứng cho {skills} trong CV, "
                    f"mình đã chấm lại và điểm thay đổi ({change}).",
                    evidence,
                )
            return aspect(
                CritiqueVerdict.PARTIAL,
                f"CV có bằng chứng cho {skills}, nhưng sau khi chấm lại điểm gần như "
                "không đổi vì các yêu cầu còn thiếu khác vẫn nặng hơn.",
                evidence,
            )
        if not_found:
            skills = ", ".join(dict.fromkeys(item.requirement for item in not_found))
            return aspect(
                CritiqueVerdict.REJECTED,
                f"Mình đã nhờ CV Agent tìm {skills} trong CV nhưng không thấy bằng chứng "
                "nào, nên điểm giữ nguyên. Nếu bạn có kinh nghiệm này, hãy ghi rõ vào CV "
                "(dự án, công nghệ đã dùng) rồi gửi lại.",
            )
        changed = []
        for job_id, before in ctx.previous_scores.items():
            after = self._score(run, job_id)
            if after is not None and abs(after - before) >= SCORE_CHANGE:
                changed.append(f"{before:.0f} → {after:.0f}")
        if changed:
            return aspect(
                CritiqueVerdict.PARTIAL,
                "Mình đã chấm lại theo ý kiến của bạn; điểm thay đổi: "
                + "; ".join(changed)
                + ".",
            )
        return aspect(
            CritiqueVerdict.REJECTED,
            "Mình đã chấm lại theo ý kiến của bạn nhưng bằng chứng trong CV không đổi, "
            "nên điểm vẫn giữ như cũ.",
        )

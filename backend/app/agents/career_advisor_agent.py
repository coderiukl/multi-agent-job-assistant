"""Career Advisor Agent: a skill plan grounded in the CV and the job market.

Goal: tell the candidate which skills to learn first, and why, using
evidence: what the evaluated jobs found missing in the CV, how many open
jobs actually ask for each skill and, when the user asks where a role leads
("5 năm nữa thì sao", "lương bao nhiêu"), what the job store says about it.

Its turn:
    observe the candidate gaps (missing requirements of the matched jobs,
    skills the found job posts ask for that the CV lacks)
    -> decide (LLM):
         CheckMarketDemand(skills)  query the Job Search Agent: how many open
                                    jobs in the job store ask for each skill
         CheckDemandTrend(role)     tool: the role's share of the jobs posted
                                    each month (rising, falling, flat)
         CheckRoleLadder(role)      tool: the role's jobs per seniority level
                                    and the skills each level asks for
         CheckSalary(role)          tool: stated salaries per level
         WritePlan(priority_skills) write the plan (tool: CareerPlanWriter)
                                    with the skills ordered by evidence
    -> observe -> decide again (bounded).

The market tools (``app.tools.market_insights``) count; they do not predict.
The plan quotes only their numbers, with their caveats, and says plainly that
anything about the years ahead is an opinion.

When the user disputes the plan ("tôi muốn theo data, không học Java"), the
agent checks the demand for what the user wants before agreeing, and says so
when the market barely asks for it.
"""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import BaseModel, Field

from app.agents.base import ActionRejected, LoopOutcome, ToolSpec, run_tool_loop
from app.core.exceptions import AppException
from app.prompts.career_advisor_agent import (
    CAREER_ADVISOR_SYSTEM_PROMPT,
    CAREER_ADVISOR_TASK_TEMPLATE,
)
from app.schemas.career_advice import CareerAdviceInput, CareerAdviceResult
from app.schemas.cv_profile import CVProfile
from app.schemas.job_matching import JobMatchingResult
from app.schemas.recommendation import (
    CritiqueAspect,
    CritiqueResponse,
    CritiqueVerdict,
    MarketOutlook,
    PipelineAgent,
    SkillDemand,
)
from app.tools.cv_search import fold, has_skill
from app.tools.market_insights import (
    MarketCheck,
    MarketInsights,
    outlook_note,
    role_terms,
)
from app.agents.matching_agent import missing_requirements

logger = logging.getLogger(__name__)

LOW_DEMAND = 3
MAX_CANDIDATES = 8
# Roles the market tools can look at in one turn (one, or two to compare).
MAX_ROLES = 2

# Requests the market tools answer, for the rules that decide without an LLM
# (on text folded to lowercase without diacritics).
TREND_INTENT = re.compile(
    r"nam nua|tuong lai|trien vong|xu huong|thi truong|con hot|co nen theo"
    r"|nhu cau tuyen|future|trend|outlook|in demand"
)
LADDER_INTENT = re.compile(
    r"nam nua|tuong lai|trien vong|thang tien|len senior|len lead|cap bac"
    r"|career path|promotion"
)
SALARY_INTENT = re.compile(
    r"(?<!chat )(?<!so )(?<!khoi )(?<!nang )(?<!dinh )\bluong\b"
    r"|thu nhap|salary|income|\bpay\b"
)


class CareerPlanner(Protocol):
    async def advise(self, advice_input: CareerAdviceInput) -> CareerAdviceResult: ...


# Asks the Job Search Agent; returns the demand per skill.
AskDemand = Callable[[list[str], str], Awaitable[list[SkillDemand]]]


class CheckMarketDemand(BaseModel):
    """Ask the Job Search Agent how many open jobs in the job store ask for
    each skill. Use it to rank candidate skills, or to check a skill the
    user wants to focus on."""

    skills: list[str] = Field(min_length=1, max_length=5)
    reason: str = Field(min_length=1, max_length=300)


class _MarketCheck(BaseModel):
    role: str = Field(
        min_length=2,
        max_length=80,
        description=(
            "Job title as job posts write it, in English and without the level, "
            "e.g. 'data engineer', 'backend developer'."
        ),
    )
    reason: str = Field(min_length=1, max_length=300)


class CheckDemandTrend(_MarketCheck):
    """Read from the job store the role's share of all jobs posted each month
    and whether it is rising, falling or flat. Use it when the user asks
    whether a direction is worth following or where it is heading."""


class CheckRoleLadder(_MarketCheck):
    """Read from the job store how the role's open jobs split across seniority
    levels (intern to director) and which skills each level asks for. Use it
    for questions about promotion or where the role leads in a few years."""


class CheckSalary(_MarketCheck):
    """Read from the job store the stated salaries of the role per level
    (median and quartiles, per currency and pay period). Use it when the user
    asks about pay."""


MARKET_CHECKS: dict[str, tuple[type[_MarketCheck], MarketCheck]] = {
    "CheckDemandTrend": (CheckDemandTrend, "trend"),
    "CheckRoleLadder": (CheckRoleLadder, "levels"),
    "CheckSalary": (CheckSalary, "salary"),
}


class WritePlan(BaseModel):
    """Write the career plan and end your turn."""

    priority_skills: list[str] = Field(
        default_factory=list,
        max_length=5,
        description="Skills to put first in the plan, most important first.",
    )
    reason: str = Field(
        min_length=1,
        max_length=500,
        description="Vietnamese: why these skills come first (cite the evidence).",
    )
    critique_verdict: CritiqueVerdict | None = Field(
        default=None,
        description="Only when the user disputed the earlier plan.",
    )
    critique_reply: str | None = Field(
        default=None,
        max_length=800,
        description="Only when the user disputed the earlier plan: Vietnamese reply citing the demand.",
    )


@dataclass
class CareerContext:
    request: str
    cv_profile: CVProfile | None
    matches: Sequence[JobMatchingResult] = ()
    market_notes: Sequence[str] = ()
    market_skills: Sequence[str] = ()
    role: str | None = None
    critique: str | None = None
    claimed_skills: Sequence[str] = ()
    previous_priorities: Sequence[str] = ()
    # Roles the CV fits best (CV Agent's candidate profile).
    candidate_roles: Sequence[str] = ()


@dataclass
class CareerRun:
    plan: CareerAdviceResult | None = None
    error: str | None = None
    demand: list[SkillDemand] = field(default_factory=list)
    priority: list[str] = field(default_factory=list)
    critique: CritiqueResponse | None = None
    outcome: LoopOutcome | None = None
    # What the market tools found, one per role with data.
    outlooks: list[MarketOutlook] = field(default_factory=list)


def market_intent(ctx: CareerContext) -> list[MarketCheck]:
    """The market tools a request calls for, in the order to run them."""
    text = fold(" ".join(part for part in (ctx.request, ctx.critique or "") if part))
    wanted: list[MarketCheck] = []
    if TREND_INTENT.search(text):
        wanted.append("trend")
    if LADDER_INTENT.search(text):
        wanted.append("levels")
    if SALARY_INTENT.search(text):
        wanted.append("salary")
    return wanted


def default_role(ctx: CareerContext) -> str | None:
    """The role to look at when the rules decide: the one the user named,
    else the one the CV fits best."""
    for role in (ctx.role, *ctx.candidate_roles):
        if role and role.strip():
            return role.strip()
    return None


def candidate_gaps(ctx: CareerContext) -> list[str]:
    """Skills the CV lacks: missing requirements of the evaluated jobs, then
    skills the found job posts ask for."""
    labels: dict[str, str] = {}
    counts: dict[str, int] = {}
    for match in ctx.matches:
        for requirement in missing_requirements(match, technical_only=True):
            if len(requirement) > 40:
                continue
            key = fold(requirement)
            labels.setdefault(key, requirement)
            counts[key] = counts.get(key, 0) + 2
    for skill in ctx.market_skills:
        if ctx.cv_profile is not None and has_skill(ctx.cv_profile, skill):
            continue
        key = fold(skill)
        labels.setdefault(key, skill)
        counts[key] = counts.get(key, 0) + 1
    ranked = sorted(counts, key=lambda key: counts[key], reverse=True)
    return [labels[key] for key in ranked][:MAX_CANDIDATES]


class CareerAdvisorAgent:
    def __init__(
        self,
        *,
        planner: CareerPlanner | None,
        llm: BaseChatModel | None = None,
        market: MarketInsights | None = None,
        max_steps: int = 6,
        timeout_seconds: float = 60.0,
    ) -> None:
        self._planner = planner
        self._market = market
        self._llm = llm
        self._max_steps = max_steps
        self._timeout_seconds = timeout_seconds

    async def run(self, ctx: CareerContext, *, ask_demand: AskDemand | None) -> CareerRun:
        run = CareerRun()
        gaps = candidate_gaps(ctx)
        checked: set[str] = set()

        async def check(action: CheckMarketDemand) -> str:
            if ask_demand is None:
                raise ActionRejected("the Job Search Agent is not available")
            skills = [s for s in dict.fromkeys(action.skills) if fold(s) not in checked]
            if not skills:
                raise ActionRejected("the demand of these skills is already known")
            checked.update(fold(skill) for skill in skills)
            answer = await ask_demand(skills, action.reason)
            known = {fold(item.skill) for item in run.demand}
            run.demand.extend(item for item in answer if fold(item.skill) not in known)
            if not answer:
                return "Job Search Agent không đếm được nhu cầu cho các kỹ năng này."
            return "Job Search Agent: " + "; ".join(
                f"{item.skill}: {item.jobs} việc" for item in answer
            )

        outlooks: dict[str, MarketOutlook] = {}
        empty_roles: set[str] = set()

        def market_tool(kind: MarketCheck):
            async def run_check(action: _MarketCheck) -> str:
                assert self._market is not None
                key = fold(" ".join(action.role.split()))
                if key in empty_roles:
                    raise ActionRejected(
                        "no job title matches this role; try the English title"
                    )
                outlook = outlooks.get(key)
                if outlook is None:
                    if len(outlooks) >= MAX_ROLES:
                        raise ActionRejected(
                            f"at most {MAX_ROLES} roles can be checked in one turn"
                        )
                    outlook = self._market.outlook(action.role)
                    if not outlook.terms:
                        raise ActionRejected("name a job title, e.g. 'data engineer'")
                if kind in outlook.checked:
                    raise ActionRejected(f"{kind} of this role is already known")
                try:
                    observation = await self._market.check(kind, outlook)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "Market statistics failed",
                        extra={"error_type": type(exc).__name__},
                    )
                    empty_roles.add(key)
                    outlooks.pop(key, None)
                    raise ActionRejected("the job store could not be read") from exc
                if not self._market.has_data(outlook):
                    empty_roles.add(key)
                    outlooks.pop(key, None)
                    return (
                        observation
                        + " Không có số liệu cho vai trò này; có thể thử tên "
                        "vị trí tiếng Anh khác."
                    )
                outlooks[key] = outlook
                return observation

            return run_check

        def market_open(kind: MarketCheck) -> bool:
            return len(outlooks) < MAX_ROLES or any(
                kind not in outlook.checked for outlook in outlooks.values()
            )

        def tools() -> list[ToolSpec]:
            specs: list[ToolSpec] = []
            unchecked = [
                skill
                for skill in [*ctx.claimed_skills, *gaps]
                if fold(skill) not in checked
            ]
            if ask_demand is not None and unchecked:
                specs.append(ToolSpec(CheckMarketDemand, check))
            if self._market is not None:
                for schema, kind in MARKET_CHECKS.values():
                    if market_open(kind):
                        specs.append(ToolSpec(schema, market_tool(kind)))
            specs.append(ToolSpec(WritePlan))
            return specs

        wanted = market_intent(ctx) if self._market is not None else []
        role = default_role(ctx)
        if role and not role_terms(role):
            role = None

        def policy(available, steps):
            names = {spec.name for spec in available}
            key = fold(" ".join(role.split())) if role else ""
            if role and key not in empty_roles:
                done = outlooks[key].checked if key in outlooks else []
                for name, (schema, kind) in MARKET_CHECKS.items():
                    if kind in wanted and kind not in done and name in names:
                        return name, schema(
                            role=role[:80],
                            reason="Người dùng hỏi về triển vọng của vị trí này.",
                        )
            if "CheckMarketDemand" in names and not run.demand:
                skills = list(dict.fromkeys([*ctx.claimed_skills, *gaps]))[:5]
                if skills:
                    return "CheckMarketDemand", CheckMarketDemand(
                        skills=skills,
                        reason="Xếp hạng các kỹ năng còn thiếu theo nhu cầu thị trường.",
                    )
            return "WritePlan", self._rule_plan(ctx, run, gaps)

        run.outcome = await run_tool_loop(
            llm=self._llm,
            system_prompt=CAREER_ADVISOR_SYSTEM_PROMPT,
            task=CAREER_ADVISOR_TASK_TEMPLATE.format(
                request=ctx.request[:500] or "(none)",
                role=ctx.role or "(not named)",
                gaps=", ".join(gaps) or "(none found)",
                notes="\n".join(ctx.market_notes) or "(no job post analysed)",
                critique=ctx.critique or "(none)",
                claimed=", ".join(ctx.claimed_skills) or "(none)",
                previous=", ".join(ctx.previous_priorities) or "(none)",
                can_check="yes" if ask_demand is not None else "no",
                candidate_roles=", ".join(ctx.candidate_roles) or "(unknown)",
                can_read_market="yes" if self._market is not None else "no",
            ),
            tools=tools,
            policy=policy,
            max_steps=self._max_steps,
            timeout_seconds=self._timeout_seconds,
            agent_name=PipelineAgent.CAREER_ADVISOR.value,
        )
        run.outlooks = list(outlooks.values())
        write: WritePlan = run.outcome.args
        run.priority = [skill for skill in write.priority_skills if skill.strip()][:5]
        await self._write(ctx, run, write)
        if ctx.critique:
            run.critique = self._critique_response(ctx, run, write)
        return run

    # ------------------------------------------------------------------
    @staticmethod
    def _rule_plan(ctx: CareerContext, run: CareerRun, gaps: Sequence[str]) -> WritePlan:
        demand = {fold(item.skill): item.jobs for item in run.demand}
        wanted = [skill for skill in ctx.claimed_skills if demand.get(fold(skill), 0) > 0]
        ranked = sorted(
            [skill for skill in gaps if fold(skill) not in {fold(w) for w in wanted}],
            key=lambda skill: demand.get(fold(skill), -1),
            reverse=True,
        )
        priority = [*wanted, *ranked][:5]
        if run.demand:
            reason = "Ưu tiên theo số tin tuyển dụng yêu cầu: " + ", ".join(
                f"{item.skill} ({item.jobs})"
                for item in sorted(run.demand, key=lambda item: item.jobs, reverse=True)[:5]
            )
        else:
            reason = "Ưu tiên các kỹ năng còn thiếu trong các việc đã so khớp."
        return WritePlan(priority_skills=priority, reason=reason[:500])

    async def _write(self, ctx: CareerContext, run: CareerRun, write: WritePlan) -> None:
        if self._planner is None:
            run.error = "NOT_CONFIGURED"
            return
        notes = list(ctx.market_notes)
        if run.demand:
            notes.append(
                "Số tin tuyển dụng đang mở yêu cầu từng kỹ năng (Job Search Agent): "
                + "; ".join(f"{item.skill}: {item.jobs}" for item in run.demand)
                + "."
            )
        for outlook in run.outlooks:
            window = (
                f" (tin đăng {outlook.window[0]} đến {outlook.window[1]})"
                if outlook.window
                else ""
            )
            notes.append(
                f"Số liệu thị trường Career Advisor Agent đọc từ kho tin tuyển dụng{window}: "
                + outlook_note(outlook)
            )
        if run.outlooks:
            caveats = list(
                dict.fromkeys(c for outlook in run.outlooks for c in outlook.caveats)
            )
            notes.append(
                "Chỉ trích dẫn các con số thị trường ở trên; mọi nhận định về "
                "nhiều năm tới phải nói rõ là nhận định, không phải số liệu. "
                "Giới hạn của số liệu: " + " ".join(caveats[:6])
            )
        if run.priority:
            notes.append(
                "Career Advisor Agent quyết định ưu tiên: "
                + ", ".join(run.priority)
                + f". Lý do: {write.reason}"
            )
        request = ctx.request or "Tôi nên học gì để phát triển sự nghiệp?"
        if ctx.critique:
            request = (
                f"{request}\n\nNgười dùng phản biện lộ trình trước: {ctx.critique}"
            )
        try:
            run.plan = await self._planner.advise(
                CareerAdviceInput(
                    user_request=request[:2_000],
                    cv_profile=ctx.cv_profile,
                    matching_results=list(ctx.matches)[:3],
                    agent_notes=[note[:1_000] for note in notes][:10],
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code = exc.code if isinstance(exc, AppException) else type(exc).__name__
            run.error = str(code)[:100]
            logger.warning(
                "Career plan failed", extra={"error_type": type(exc).__name__}
            )

    @staticmethod
    def _critique_response(
        ctx: CareerContext, run: CareerRun, write: WritePlan
    ) -> CritiqueResponse:
        def response(verdict: CritiqueVerdict, reply: str) -> CritiqueResponse:
            evidence = [
                f"{item.skill}: {item.jobs} tin tuyển dụng" for item in run.demand
            ][:6]
            return CritiqueResponse(
                agent=PipelineAgent.CAREER_ADVISOR,
                aspect=CritiqueAspect.CAREER_PLAN,
                verdict=verdict,
                reply=reply[:1_000],
                evidence=evidence,
            )

        if run.plan is None:
            return response(
                CritiqueVerdict.REJECTED,
                "Lần này mình chưa lập lại được lộ trình, bạn thử gửi lại sau nhé.",
            )
        if write.critique_verdict is not None and write.critique_reply:
            return response(write.critique_verdict, write.critique_reply)

        demand = {fold(item.skill): item for item in run.demand}
        claimed = [demand[fold(s)] for s in ctx.claimed_skills if fold(s) in demand]
        if claimed:
            low = [item for item in claimed if item.jobs < LOW_DEMAND]
            if not low:
                return response(
                    CritiqueVerdict.ACCEPTED,
                    "Mình đồng ý: thị trường đang cần "
                    + ", ".join(f"{item.skill} ({item.jobs} tin)" for item in claimed)
                    + ", nên lộ trình mới ưu tiên hướng bạn chọn.",
                )
            return response(
                CritiqueVerdict.PARTIAL,
                "Mình đã điều chỉnh lộ trình theo ý bạn, nhưng lưu ý hiện chỉ có "
                + ", ".join(f"{item.jobs} tin yêu cầu {item.skill}" for item in low)
                + ", nên vẫn giữ một số kỹ năng thị trường cần nhiều hơn.",
            )
        return response(
            CritiqueVerdict.PARTIAL,
            "Mình đã lập lại lộ trình có tính đến ý kiến của bạn"
            + (f"; ưu tiên: {', '.join(run.priority)}." if run.priority else "."),
        )

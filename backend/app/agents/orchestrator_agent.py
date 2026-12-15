"""Orchestrator Agent of the job assistant workflow.

The Orchestrator owns the plan:

1. It reads the user's message with the conversation context and decides
   what the user wants (``analyze``): an LLM with structured output, and
   keyword rules when the LLM is unavailable or fails.
2. It turns those goals into a plan, the agents the request needs, in
   data-dependency order (``plan_steps``), and lists the inputs the user
   still has to give (a CV, a job description...).
3. Every worker reports back to it, and it hands the run to the first
   planned step whose output is missing or out of date (``decide``).

A step's output goes out of date when an agent it depends on redoes its
work after the Reviewer's feedback. The Reviewer itself routes either back
to a worker or on to the Final Recommendation Agent; the Orchestrator only
sends the run there itself when the plan is done or the step budget is used.
"""

import asyncio
import logging
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel

from app.prompts.orchestrator import ORCHESTRATOR_PROMPT
from app.schemas.recommendation import (
    PIPELINE_STEPS,
    ConversationTurn,
    JobPosting,
    MissingInput,
    PipelineAgent,
    RequestAnalysis,
    RequestAnalysisDraft,
    UserGoal,
)

logger = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 4_000

STEP_TASKS: dict[PipelineAgent, str] = {
    PipelineAgent.CV_PARSER: (
        "Đọc CV đã tải lên, trích xuất thông tin có cấu trúc và kiểm tra CV "
        "có đủ kỹ năng, kinh nghiệm/dự án và học vấn hay không."
    ),
    PipelineAgent.CANDIDATE_PROFILER: (
        "Lập hồ sơ ứng viên từ CV: vị trí phù hợp, cấp độ, kỹ năng cốt lõi và "
        "các truy vấn tìm việc."
    ),
    PipelineAgent.JOB_SEARCH: (
        "Tìm các tin tuyển dụng phù hợp với yêu cầu và hồ sơ trong kho việc làm."
    ),
    PipelineAgent.JD_PARSER: (
        "Phân tích JD thành danh sách yêu cầu và đánh giá JD nào đủ dữ liệu để so khớp."
    ),
    PipelineAgent.MATCHING: (
        "So khớp CV với từng JD cần đánh giá, chấm điểm theo bằng chứng trong CV."
    ),
    PipelineAgent.CV_ANALYST: (
        "Đánh giá chất lượng CV: điểm mạnh, điểm yếu và các chỉnh sửa cụ thể."
    ),
    PipelineAgent.CAREER_ADVISOR: (
        "Lập lộ trình kỹ năng và nghề nghiệp dựa trên hồ sơ và yêu cầu của thị trường."
    ),
    PipelineAgent.COVER_LETTER_WRITER: (
        "Viết thư ứng tuyển cho công việc người dùng chọn, chỉ dùng thông tin có "
        "trong CV."
    ),
    PipelineAgent.REVIEWER: (
        "Kiểm tra chất lượng toàn bộ kết quả trước khi trả lời người dùng."
    ),
    PipelineAgent.FINAL_RECOMMENDATION: (
        "Tổng hợp câu trả lời cuối cùng cho yêu cầu của người dùng."
    ),
}

# Agents each goal needs, before the Reviewer. "cv" steps only when a CV is
# attached.
GOAL_STEPS: dict[UserGoal, frozenset[PipelineAgent]] = {
    UserGoal.RECOMMEND_JOBS: frozenset(
        {
            PipelineAgent.CV_PARSER,
            PipelineAgent.CANDIDATE_PROFILER,
            PipelineAgent.JOB_SEARCH,
            PipelineAgent.JD_PARSER,
            PipelineAgent.MATCHING,
        }
    ),
    UserGoal.SEARCH_JOBS: frozenset(
        {PipelineAgent.JOB_SEARCH, PipelineAgent.JD_PARSER}
    ),
    UserGoal.MATCH_JOB: frozenset(
        {PipelineAgent.CV_PARSER, PipelineAgent.JD_PARSER, PipelineAgent.MATCHING}
    ),
    UserGoal.REVIEW_CV: frozenset({PipelineAgent.CV_PARSER, PipelineAgent.CV_ANALYST}),
    UserGoal.CAREER_PLAN: frozenset(
        {
            PipelineAgent.JOB_SEARCH,
            PipelineAgent.JD_PARSER,
            PipelineAgent.CAREER_ADVISOR,
        }
    ),
    UserGoal.COVER_LETTER: frozenset(
        {
            PipelineAgent.CV_PARSER,
            PipelineAgent.JD_PARSER,
            PipelineAgent.COVER_LETTER_WRITER,
        }
    ),
    UserGoal.GENERAL: frozenset(),
}

# With a CV, searching and career planning also profile and match the CV.
CV_EXTRA_STEPS: dict[UserGoal, frozenset[PipelineAgent]] = {
    UserGoal.SEARCH_JOBS: frozenset(
        {
            PipelineAgent.CV_PARSER,
            PipelineAgent.CANDIDATE_PROFILER,
            PipelineAgent.MATCHING,
        }
    ),
    UserGoal.CAREER_PLAN: frozenset(
        {
            PipelineAgent.CV_PARSER,
            PipelineAgent.CANDIDATE_PROFILER,
            PipelineAgent.MATCHING,
        }
    ),
}

DEFAULT_CV_REQUEST = "Đánh giá CV của tôi và đề xuất công việc phù hợp."


@dataclass(frozen=True)
class RequestContext:
    message: str
    has_cv: bool
    history: Sequence[ConversationTurn] = field(default_factory=tuple)
    previous_jobs: Sequence[JobPosting] = field(default_factory=tuple)


@dataclass(frozen=True)
class OrchestratorDecision:
    agent: PipelineAgent
    task: str
    reason: str


# --------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------
def goal_inputs_missing(
    goal: UserGoal,
    *,
    has_cv: bool,
    has_target_job: bool,
    has_topic: bool,
) -> list[MissingInput]:
    missing: list[MissingInput] = []
    if (
        goal
        in {
            UserGoal.RECOMMEND_JOBS,
            UserGoal.MATCH_JOB,
            UserGoal.REVIEW_CV,
            UserGoal.COVER_LETTER,
        }
        and not has_cv
    ):
        missing.append(MissingInput.CV)
    if goal in {UserGoal.MATCH_JOB, UserGoal.COVER_LETTER} and not has_target_job:
        missing.append(MissingInput.JOB_DESCRIPTION)
    if goal in {UserGoal.SEARCH_JOBS, UserGoal.CAREER_PLAN} and not (
        has_cv or has_topic
    ):
        missing.append(MissingInput.SEARCH_TOPIC)
    return missing


def runnable_goals(
    goals: Sequence[UserGoal],
    *,
    has_cv: bool,
    has_target_job: bool,
    has_topic: bool,
) -> tuple[list[UserGoal], list[MissingInput]]:
    """Goals the agents can work on now, and the inputs the others lack."""
    runnable: list[UserGoal] = []
    missing: list[MissingInput] = []
    for goal in goals:
        lacking = goal_inputs_missing(
            goal, has_cv=has_cv, has_target_job=has_target_job, has_topic=has_topic
        )
        if lacking:
            missing.extend(item for item in lacking if item not in missing)
        else:
            runnable.append(goal)
    return runnable, missing


def plan_steps(goals: Sequence[UserGoal], *, has_cv: bool) -> list[PipelineAgent]:
    steps: set[PipelineAgent] = set()
    for goal in goals:
        steps |= GOAL_STEPS[goal]
        if has_cv:
            steps |= CV_EXTRA_STEPS.get(goal, frozenset())
    if steps:
        steps.add(PipelineAgent.REVIEWER)
    return [step for step in PIPELINE_STEPS if step in steps]


# --------------------------------------------------------------------------
# Rule-based request analysis (fallback)
# --------------------------------------------------------------------------
def fold(text: str) -> str:
    """Lowercase without Vietnamese diacritics, for keyword matching."""
    text = text.replace("đ", "d").replace("Đ", "D")
    decomposed = unicodedata.normalize("NFD", text.casefold())
    return "".join(char for char in decomposed if unicodedata.category(char) != "Mn")


GOAL_KEYWORDS: tuple[tuple[UserGoal, tuple[str, ...]], ...] = (
    (
        UserGoal.COVER_LETTER,
        ("thu ung tuyen", "cover letter", "thu xin viec", "motivation letter"),
    ),
    (
        UserGoal.MATCH_JOB,
        ("so khop", "match", "muc do phu hop", "co phu hop", "phu hop voi jd"),
    ),
    (
        UserGoal.REVIEW_CV,
        (
            "nhan xet cv",
            "danh gia cv",
            "sua cv",
            "cai thien cv",
            "review cv",
            "phan tich cv",
            "chinh cv",
            "viet lai cv",
        ),
    ),
    (
        UserGoal.CAREER_PLAN,
        (
            "lo trinh",
            "roadmap",
            "nen hoc",
            "hoc gi",
            "ky nang can",
            "dinh huong",
            "phat trien su nghiep",
            "career",
        ),
    ),
    (
        UserGoal.RECOMMEND_JOBS,
        ("de xuat viec", "goi y viec", "viec nao phu hop", "cong viec phu hop"),
    ),
    (
        UserGoal.SEARCH_JOBS,
        ("tim viec", "tim job", "tim cong viec", "tuyen dung", "viec lam", "job"),
    ),
)

JD_MARKERS = (
    "yeu cau",
    "requirement",
    "mo ta cong viec",
    "job description",
    "responsibilit",
    "quyen loi",
    "trach nhiem",
    "benefit",
)

ORDINALS = {
    "mot": 1,
    "dau": 1,
    "dau tien": 1,
    "hai": 2,
    "ba": 3,
    "bon": 4,
    "tu": 4,
    "nam": 5,
}


def rule_job_refs(message: str) -> list[str]:
    folded = fold(message)
    refs = [f"J{number}" for number in re.findall(r"\bj(\d{1,2})\b", folded)]
    for match in re.finditer(
        r"(?:viec|job|cong viec)\s+(?:thu|so)\s+"
        r"(\d{1,2}|dau tien|mot|hai|ba|bon|tu|nam)",
        folded,
    ):
        token = match.group(1)
        number = int(token) if token.isdigit() else ORDINALS.get(token)
        if number:
            refs.append(f"J{number}")
    if re.search(r"(?:viec|job|cong viec)\s+dau tien", folded):
        refs.append("J1")
    return list(dict.fromkeys(refs))[:5]


def looks_like_jd(message: str) -> bool:
    folded = fold(message)
    return len(message) >= 300 and sum(marker in folded for marker in JD_MARKERS) >= 2


def rule_analysis(context: RequestContext) -> RequestAnalysisDraft:
    message = context.message.strip()
    folded = fold(message)
    goals = [
        goal
        for goal, keywords in GOAL_KEYWORDS
        if any(re.search(rf"\b{re.escape(word)}\b", folded) for word in keywords)
    ]
    jd_in_message = looks_like_jd(message)
    targeted = {UserGoal.MATCH_JOB, UserGoal.COVER_LETTER}
    if jd_in_message or targeted & set(goals) or UserGoal.RECOMMEND_JOBS in goals:
        # Words like "job" or "tuyển dụng" inside a pasted JD, or next to a
        # request about one job, do not ask for a search.
        goals = [goal for goal in goals if goal != UserGoal.SEARCH_JOBS]
    if jd_in_message:
        goals = [goal for goal in goals if goal != UserGoal.RECOMMEND_JOBS]
        if not goals:
            goals = [UserGoal.MATCH_JOB]
    if not goals:
        goals = (
            [UserGoal.RECOMMEND_JOBS]
            if context.has_cv and len(message) < 80
            else [UserGoal.GENERAL]
        )
    # Without an LLM the message itself is the search topic (hybrid search
    # copes with full sentences). With a CV, career planning searches with
    # the candidate's own roles instead.
    topical = UserGoal.SEARCH_JOBS in goals or (
        UserGoal.CAREER_PLAN in goals and not context.has_cv
    )
    search_query = message[:200] if topical and not jd_in_message else None
    return RequestAnalysisDraft(
        goals=goals[:3],
        summary=(message[:280] or DEFAULT_CV_REQUEST),
        search_query=search_query,
        job_refs=rule_job_refs(message),
        jd_in_message=jd_in_message,
    )


def format_history(history: Sequence[ConversationTurn]) -> str:
    if not history:
        return "(this is the first message)"
    return "\n".join(
        f"User: {turn.user[:300]}\nAssistant: {turn.assistant[:400]}"
        for turn in history[-4:]
    )


def format_previous_jobs(jobs: Sequence[JobPosting]) -> str:
    if not jobs:
        return "(none)"
    return "\n".join(
        f"J{index}: {job.title}"
        + (f" | {job.company}" if job.company else "")
        + (f" | {job.location}" if job.location else "")
        for index, job in enumerate(jobs, 1)
    )


# --------------------------------------------------------------------------
# Agent
# --------------------------------------------------------------------------
class OrchestratorAgent:
    def __init__(
        self,
        *,
        llm: BaseChatModel | None = None,
        structured_output_method: str = "function_calling",
        timeout_seconds: float = 45.0,
        max_steps: int = 30,
    ) -> None:
        if max_steps < len(PIPELINE_STEPS):
            raise ValueError("max_steps must cover one pass of the pipeline.")
        self._structured_llm = (
            llm.with_structured_output(
                RequestAnalysisDraft, method=structured_output_method
            )
            if llm is not None
            else None
        )
        self._timeout_seconds = timeout_seconds
        self._max_steps = max_steps

    async def analyze(self, context: RequestContext) -> RequestAnalysis:
        message = context.message.strip() or (
            DEFAULT_CV_REQUEST if context.has_cv else ""
        )
        context = RequestContext(
            message=message,
            has_cv=context.has_cv,
            history=context.history,
            previous_jobs=context.previous_jobs,
        )
        draft = await self._ask_llm(context) if message else None
        source = "llm"
        if draft is None:
            draft = rule_analysis(context)
            source = "rules"
        refs = [
            ref.strip().upper()
            for ref in draft.job_refs
            if re.fullmatch(r"J\d{1,2}", ref.strip().upper())
            and 1 <= int(ref.strip()[1:]) <= len(context.previous_jobs)
        ]
        return RequestAnalysis(
            **draft.model_dump(exclude={"job_refs"}),
            job_refs=list(dict.fromkeys(refs)),
            source=source,
        )

    async def _ask_llm(self, context: RequestContext) -> RequestAnalysisDraft | None:
        if self._structured_llm is None:
            return None
        prompt = ORCHESTRATOR_PROMPT.invoke(
            {
                "has_cv": "yes" if context.has_cv else "no",
                "history": format_history(context.history),
                "previous_jobs": format_previous_jobs(context.previous_jobs),
                "message": context.message[:MAX_MESSAGE_CHARS],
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
                    if isinstance(result, RequestAnalysisDraft)
                    else RequestAnalysisDraft.model_validate(result)
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Orchestrator request analysis failed",
                    extra={"attempt": attempt + 1, "error_type": type(exc).__name__},
                )
        return None

    def decide(
        self,
        *,
        plan: Sequence[PipelineAgent],
        completed: Sequence[PipelineAgent],
        steps_taken: int,
    ) -> OrchestratorDecision:
        if steps_taken >= self._max_steps:
            return OrchestratorDecision(
                agent=PipelineAgent.FINAL_RECOMMENDATION,
                task=STEP_TASKS[PipelineAgent.FINAL_RECOMMENDATION],
                reason=(
                    "Đã dùng hết số bước điều phối cho phép; tổng hợp với kết "
                    "quả hiện có."
                ),
            )

        done = set(completed)
        previous: PipelineAgent | None = None
        for agent in plan:
            if agent in done:
                previous = agent
                continue
            reason = (
                f"Đã có kết quả của {previous.value}; bước tiếp theo trong kế hoạch."
                if previous is not None
                else "Bước đầu tiên của kế hoạch cho yêu cầu này."
            )
            return OrchestratorDecision(
                agent=agent, task=STEP_TASKS[agent], reason=reason
            )

        return OrchestratorDecision(
            agent=PipelineAgent.FINAL_RECOMMENDATION,
            task=STEP_TASKS[PipelineAgent.FINAL_RECOMMENDATION],
            reason=(
                "Mọi bước trong kế hoạch đã hoàn thành."
                if plan
                else "Yêu cầu không cần agent xử lý; trả lời trực tiếp."
            ),
        )

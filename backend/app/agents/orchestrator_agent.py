"""Orchestrator Agent: owns the user's request from the message to the answer.

Goal: answer what the user asked, using only the agents the request needs.

1. ``analyze``: read the message with the conversation context and decide
   what the user wants (an LLM with structured output; keyword rules when it
   is unavailable). This includes the user disputing the previous answer
   (``critique``): which result, what they claim.
2. ``plan_steps``: turn the goals into the agents to run, in data-dependency
   order, and list the inputs the user still has to give.
3. ``decide``: every agent reports back; the Orchestrator chooses who works
   next. Usually the plan decides. At a real choice point, an agent asking
   another agent to redo work, or an agent that failed or found nothing, an
   LLM chooses with a tool call (``HandoffToAgent`` / ``FinishWorkflow``)
   between the options the rules allow (honour or decline the request,
   retry, continue the plan, finish). Without an LLM the rules decide.
4. When it finishes, it composes the answer (tool: ``AnswerComposer``).
"""

import asyncio
import logging
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import BaseModel, Field

from app.agents.base import ToolSpec, run_tool_loop
from app.prompts.orchestrator import (
    ORCHESTRATOR_DECIDE_SYSTEM_PROMPT,
    ORCHESTRATOR_DECIDE_TASK_TEMPLATE,
    ORCHESTRATOR_PROMPT,
)
from app.schemas.agent_protocol import DecisionSource, ReportStatus
from app.schemas.recommendation import (
    PIPELINE_STEPS,
    STEP_DEPENDENCIES,
    ApprovedLetter,
    ConversationTurn,
    CritiqueAspect,
    FinalRecommendation,
    JobPosting,
    MissingInput,
    PipelineAgent,
    PipelineMessage,
    RequestAnalysis,
    RequestAnalysisDraft,
    UserGoal,
)

logger = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 4_000

OrchestratorMode = Literal["llm", "rules"]

STEP_TASKS: dict[PipelineAgent, str] = {
    PipelineAgent.CV: (
        "Chuẩn bị hồ sơ CV cho các agent khác: kiểm tra CV đủ kỹ năng, kinh "
        "nghiệm/dự án và học vấn (đọc lại file nếu thiếu), lập hồ sơ ứng viên "
        "và đánh giá CV khi người dùng yêu cầu."
    ),
    PipelineAgent.JOB_SEARCH: (
        "Tìm các tin tuyển dụng phù hợp với yêu cầu và hồ sơ, phân tích JD "
        "thành danh sách yêu cầu."
    ),
    PipelineAgent.MATCHING: (
        "So khớp CV với từng công việc cần đánh giá, kiểm chứng các yêu cầu bị "
        "chấm thiếu với CV Agent khi cần."
    ),
    PipelineAgent.CAREER_ADVISOR: (
        "Lập lộ trình kỹ năng dựa trên hồ sơ và nhu cầu thị trường (hỏi Job "
        "Search Agent về số tin tuyển dụng), trả lời câu hỏi về triển vọng, "
        "thăng tiến và lương bằng số liệu đọc từ kho tin tuyển dụng."
    ),
    PipelineAgent.COVER_LETTER_WRITER: (
        "Viết thư ứng tuyển cho công việc người dùng chọn; mọi chi tiết phải "
        "có trong CV (kiểm chứng với CV Agent)."
    ),
    PipelineAgent.REVIEWER: (
        "Kiểm tra chất lượng toàn bộ kết quả trước khi trả lời người dùng."
    ),
}

# Agents each goal needs, before the Reviewer.
GOAL_STEPS: dict[UserGoal, frozenset[PipelineAgent]] = {
    UserGoal.RECOMMEND_JOBS: frozenset(
        {PipelineAgent.CV, PipelineAgent.JOB_SEARCH, PipelineAgent.MATCHING}
    ),
    UserGoal.SEARCH_JOBS: frozenset({PipelineAgent.JOB_SEARCH}),
    UserGoal.MATCH_JOB: frozenset({PipelineAgent.CV, PipelineAgent.MATCHING}),
    UserGoal.REVIEW_CV: frozenset({PipelineAgent.CV}),
    UserGoal.CAREER_PLAN: frozenset(
        {PipelineAgent.JOB_SEARCH, PipelineAgent.CAREER_ADVISOR}
    ),
    UserGoal.COVER_LETTER: frozenset(
        {PipelineAgent.CV, PipelineAgent.COVER_LETTER_WRITER}
    ),
    UserGoal.CRITIQUE: frozenset(),
    UserGoal.GENERAL: frozenset(),
}

# With a CV, searching and career planning also use and match the CV.
CV_EXTRA_STEPS: dict[UserGoal, frozenset[PipelineAgent]] = {
    UserGoal.SEARCH_JOBS: frozenset({PipelineAgent.CV, PipelineAgent.MATCHING}),
    UserGoal.CAREER_PLAN: frozenset({PipelineAgent.CV, PipelineAgent.MATCHING}),
}

# A critique goes to the agent that produced the disputed result (and the
# agents it needs).
CRITIQUE_STEPS: dict[CritiqueAspect, frozenset[PipelineAgent]] = {
    CritiqueAspect.JOB_FIT: frozenset({PipelineAgent.CV, PipelineAgent.MATCHING}),
    CritiqueAspect.JOB_PREFERENCE: frozenset({PipelineAgent.JOB_SEARCH}),
    CritiqueAspect.CV_REVIEW: frozenset({PipelineAgent.CV}),
    CritiqueAspect.CAREER_PLAN: frozenset({PipelineAgent.CAREER_ADVISOR}),
    CritiqueAspect.COVER_LETTER: frozenset(
        {PipelineAgent.CV, PipelineAgent.COVER_LETTER_WRITER}
    ),
}
CRITIQUE_CV_EXTRA: dict[CritiqueAspect, frozenset[PipelineAgent]] = {
    CritiqueAspect.JOB_PREFERENCE: frozenset({PipelineAgent.CV, PipelineAgent.MATCHING}),
    CritiqueAspect.CAREER_PLAN: frozenset({PipelineAgent.CV}),
}

DEFAULT_CV_REQUEST = "Đánh giá CV của tôi và đề xuất công việc phù hợp."


@dataclass(frozen=True)
class RequestContext:
    message: str
    has_cv: bool
    history: Sequence[ConversationTurn] = field(default_factory=tuple)
    previous_jobs: Sequence[JobPosting] = field(default_factory=tuple)
    previous: FinalRecommendation | None = None
    approved_letters: Sequence[ApprovedLetter] = field(default_factory=tuple)


# --------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------
def goal_inputs_missing(
    goal: UserGoal,
    *,
    has_cv: bool,
    has_target_job: bool,
    has_topic: bool,
    has_previous: bool = False,
    critique_aspect: CritiqueAspect | None = None,
    letter_approved: bool = False,
) -> list[MissingInput]:
    """letter_approved: the user already approved a letter for the target
    job and did not ask for a new version."""
    missing: list[MissingInput] = []
    if goal == UserGoal.CRITIQUE:
        if not has_previous:
            return [MissingInput.PREVIOUS_RESULT]
        needs_cv = {
            CritiqueAspect.JOB_FIT,
            CritiqueAspect.CV_REVIEW,
            CritiqueAspect.COVER_LETTER,
        }
        if critique_aspect in needs_cv and not has_cv:
            missing.append(MissingInput.CV)
        if (
            critique_aspect in {CritiqueAspect.JOB_FIT, CritiqueAspect.COVER_LETTER}
            and not has_target_job
        ):
            missing.append(MissingInput.PREVIOUS_RESULT)
        return missing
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
    if goal == UserGoal.COVER_LETTER and has_target_job and letter_approved:
        missing.append(MissingInput.LETTER_REWRITE)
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
    has_previous: bool = False,
    critique_aspect: CritiqueAspect | None = None,
    letter_approved: bool = False,
) -> tuple[list[UserGoal], list[MissingInput]]:
    """Goals the agents can work on now, and the inputs the others lack."""
    runnable: list[UserGoal] = []
    missing: list[MissingInput] = []
    for goal in goals:
        lacking = goal_inputs_missing(
            goal,
            has_cv=has_cv,
            has_target_job=has_target_job,
            has_topic=has_topic,
            has_previous=has_previous,
            critique_aspect=critique_aspect,
            letter_approved=letter_approved,
        )
        if lacking:
            missing.extend(item for item in lacking if item not in missing)
        else:
            runnable.append(goal)
    return runnable, missing


def plan_steps(
    goals: Sequence[UserGoal],
    *,
    has_cv: bool,
    critique_aspect: CritiqueAspect | None = None,
) -> list[PipelineAgent]:
    steps: set[PipelineAgent] = set()
    for goal in goals:
        steps |= GOAL_STEPS[goal]
        if has_cv:
            steps |= CV_EXTRA_STEPS.get(goal, frozenset())
        if goal == UserGoal.CRITIQUE and critique_aspect is not None:
            steps |= CRITIQUE_STEPS[critique_aspect]
            if has_cv:
                steps |= CRITIQUE_CV_EXTRA.get(critique_aspect, frozenset())
    if not has_cv:
        steps.discard(PipelineAgent.CV)
        steps.discard(PipelineAgent.MATCHING)
    if steps:
        steps.add(PipelineAgent.REVIEWER)
    return [step for step in PIPELINE_STEPS if step in steps]


def next_step(
    plan: Sequence[PipelineAgent], completed: Sequence[PipelineAgent]
) -> PipelineAgent | None:
    """The first planned step whose output is missing or out of date and
    whose planned inputs are ready."""
    done = set(completed)
    planned = set(plan)
    for agent in plan:
        if agent in done:
            continue
        if STEP_DEPENDENCIES[agent] & planned <= done:
            return agent
    return None


# --------------------------------------------------------------------------
# Rule-based request analysis (fallback)
# --------------------------------------------------------------------------
def fold(text: str) -> str:
    """Lowercase without Vietnamese diacritics, for keyword matching."""
    text = text.replace("đ", "d").replace("Đ", "D")
    decomposed = unicodedata.normalize("NFD", text.casefold())
    return "".join(char for char in decomposed if unicodedata.category(char) != "Mn")


def _has_any(folded: str, words: Sequence[str]) -> bool:
    return any(re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", folded) for word in words)


GOAL_KEYWORDS: tuple[tuple[UserGoal, tuple[str, ...]], ...] = (
    (
        UserGoal.COVER_LETTER,
        (
            "thu ung tuyen",
            "cover letter",
            "thu xin viec",
            "motivation letter",
            "viet thu",
            "viet lai thu",
            "sua thu",
            "sua lai thu",
        ),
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
            # Where a role leads: answered with the Career Advisor's market tools.
            "nam nua",
            "tuong lai",
            "trien vong",
            "thang tien",
            "muc luong",
            "luong bao nhieu",
            "thu nhap",
            "co nen theo",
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

# Words of someone disputing the previous answer.
# The user asks for another version of a letter ("viết lại thư cho J2").
REWRITE_MARKERS = (
    "viet lai",
    "lam lai",
    "sua lai",
    "sua thu",
    "chinh lai",
    "ban moi",
    "ban khac",
    "thu moi",
    "thu khac",
    "thay the",
    "rewrite",
)

CRITIQUE_MARKERS = (
    # Not a bare "sai": "Sài Gòn" folds to "sai gon".
    "sai roi",
    "bi sai",
    "la sai",
    "noi sai",
    "danh gia sai",
    "cham sai",
    "khong dung",
    "chua dung",
    "khong chinh xac",
    "chua chinh xac",
    "vo ly",
    "khong hop ly",
    "chua hop ly",
    "khong dong y",
    "nham roi",
    "nham lan",
    "bi nham",
    "sao lai",
    "sao bao",
    "tai sao lai",
    "toi co",
    "minh co",
    "em co",
    "toi da co",
    "toi biet",
    "khong phai",
    "khong muon",
    "chi muon",
    "khong hop",
    "chua cong bang",
    "khong cong bang",
    "danh gia thap",
    "cham thap",
    "viet lai thu",
    "sua thu",
    "sua lai thu",
)

PREFERENCE_MARKERS = (
    "khong muon",
    "chi muon",
    "khong hop",
    "viec khac",
    "khong phai",
    "remote",
    "lam tu xa",
    "thanh pho khac",
)

# Skills recognised in a critique when the earlier answer does not name them.
COMMON_SKILLS = (
    "Docker",
    "Kubernetes",
    "K8s",
    "AWS",
    "Azure",
    "GCP",
    "Python",
    "Java",
    "JavaScript",
    "TypeScript",
    "React",
    "Node.js",
    "NodeJS",
    "SQL",
    "PostgreSQL",
    "MySQL",
    "MongoDB",
    "Redis",
    "Kafka",
    "Spark",
    "Git",
    "Linux",
    "CI/CD",
    "Terraform",
    "Figma",
    "Excel",
    "Power BI",
    "Tableau",
    "Golang",
    "C#",
    ".NET",
    "PHP",
    "Laravel",
    "Django",
    "FastAPI",
    "Flask",
    "Spring Boot",
    "Vue",
    "Angular",
    "Flutter",
    "Kotlin",
    "Swift",
    "Machine Learning",
    "Deep Learning",
    "NLP",
    "LLM",
    "Data Analysis",
    "Data Engineering",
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


def previous_vocabulary(previous: FinalRecommendation | None) -> list[str]:
    """Skill names the previous answer used (gaps, requirements, plan)."""
    if previous is None:
        return []
    words: list[str] = []
    for job in previous.recommended_jobs:
        words.extend([*job.gaps, *job.missing_mandatory, *job.skills])
    words.extend(gap.skill for gap in previous.skill_gaps)
    if previous.career_plan is not None:
        words.extend(gap.skill for gap in previous.career_plan.skill_gaps)
    return [word for word in dict.fromkeys(words) if 1 < len(word) <= 40]


def rule_claimed_skills(message: str, previous: FinalRecommendation | None) -> list[str]:
    folded = fold(message)
    found: list[str] = []
    for word in [*previous_vocabulary(previous), *COMMON_SKILLS]:
        key = fold(word)
        if key and _has_any(folded, [key]) and key not in {fold(item) for item in found}:
            found.append(word)
    return found[:5]


def rule_critique_aspect(
    message: str, previous: FinalRecommendation | None
) -> CritiqueAspect | None:
    if previous is None:
        return None
    folded = fold(message)
    if previous.cover_letter is not None and _has_any(
        folded, ("thu", "cover letter", "thu ung tuyen")
    ):
        return CritiqueAspect.COVER_LETTER
    if previous.career_plan is not None and _has_any(
        folded, ("lo trinh", "roadmap", "hoc", "dinh huong", "huong di")
    ):
        return CritiqueAspect.CAREER_PLAN
    if previous.cv_review is not None and _has_any(
        folded, ("nhan xet", "danh gia cv", "diem cv", "cv cua toi")
    ):
        return CritiqueAspect.CV_REVIEW
    has_jobs = bool(previous.recommended_jobs or previous.job_listings)
    if has_jobs and _has_any(folded, PREFERENCE_MARKERS):
        return CritiqueAspect.JOB_PREFERENCE
    if previous.recommended_jobs:
        return CritiqueAspect.JOB_FIT
    if previous.cv_review is not None:
        return CritiqueAspect.CV_REVIEW
    if previous.career_plan is not None:
        return CritiqueAspect.CAREER_PLAN
    if previous.cover_letter is not None:
        return CritiqueAspect.COVER_LETTER
    if previous.job_listings:
        return CritiqueAspect.JOB_PREFERENCE
    return None


def rule_analysis(context: RequestContext) -> RequestAnalysisDraft:
    message = context.message.strip()
    folded = fold(message)
    goals = [
        goal
        for goal, keywords in GOAL_KEYWORDS
        if any(re.search(rf"\b{re.escape(word)}\b", folded) for word in keywords)
    ]
    jd_in_message = looks_like_jd(message)

    aspect: CritiqueAspect | None = None
    if (
        context.previous is not None
        and not jd_in_message
        and _has_any(folded, CRITIQUE_MARKERS)
    ):
        aspect = rule_critique_aspect(message, context.previous)
        if aspect is not None:
            # A critique replaces the goals its words would otherwise suggest
            # ("viết lại thư" is not a new cover letter request).
            goals = [UserGoal.CRITIQUE]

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
    topical = (
        UserGoal.SEARCH_JOBS in goals
        or (UserGoal.CAREER_PLAN in goals and not context.has_cv)
        or aspect == CritiqueAspect.JOB_PREFERENCE
    )
    search_query = message[:200] if topical and not jd_in_message else None
    return RequestAnalysisDraft(
        goals=goals[:3],
        summary=(message[:280] or DEFAULT_CV_REQUEST),
        search_query=search_query,
        job_refs=rule_job_refs(message),
        jd_in_message=jd_in_message,
        critique_aspect=aspect,
        critique=message[:400] if aspect is not None else None,
        claimed_skills=(
            rule_claimed_skills(message, context.previous) if aspect is not None else []
        ),
        rewrite_approved_letter=bool(context.approved_letters)
        and _has_any(folded, REWRITE_MARKERS),
    )


def format_history(history: Sequence[ConversationTurn]) -> str:
    if not history:
        return "(this is the first message)"
    return "\n".join(
        f"User: {turn.user[:300]}\nAssistant: {turn.assistant[:400]}"
        for turn in history[-4:]
    )


def format_approved_letters(letters: Sequence[ApprovedLetter]) -> str:
    if not letters:
        return "(none)"
    return "\n".join(
        f"- {letter.job.title}"
        + (f" | {letter.job.company}" if letter.job.company else "")
        + f" (subject: {letter.subject[:120]})"
        for letter in letters[-5:]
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


def format_previous_answer(previous: FinalRecommendation | None) -> str:
    if previous is None:
        return "(none)"
    lines = [
        f"Goals: {', '.join(goal.value for goal in previous.goals) or '-'}",
        f"Headline: {previous.headline[:200]}",
    ]
    refs = {job.job_id: index for index, job in enumerate(previous.job_postings, 1)}
    for job in previous.recommended_jobs[:5]:
        ref = refs.get(job.job_id)
        lines.append(
            f"J{ref if ref else '?'} {job.title}: score {job.overall_score:.0f}, "
            f"gaps: {'; '.join(job.gaps[:3]) or 'none'}"
        )
    if previous.cv_review is not None:
        lines.append(f"CV review: {previous.cv_review.overall_score:.0f}/100")
    if previous.career_plan is not None:
        lines.append(
            "Career plan priorities: "
            + (", ".join(previous.career_plan.top_priority_skills) or "-")
        )
    if previous.cover_letter is not None:
        job = previous.cover_letter_job
        lines.append(f"Cover letter for: {job.title if job else 'a job'}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Decision: who works next
# --------------------------------------------------------------------------
class HandoffToAgent(BaseModel):
    """Give the next task to one of the agents listed as options."""

    agent: PipelineAgent = Field(description="One of the agents listed as options.")
    reason: str = Field(min_length=1, max_length=400)


class FinishWorkflow(BaseModel):
    """Stop and answer the user with the results so far."""

    reason: str = Field(min_length=1, max_length=400)


OptionKind = Literal["request", "step", "retry", "finish"]


@dataclass(frozen=True)
class Option:
    kind: OptionKind
    agent: PipelineAgent | None
    task: str
    reason: str
    request: PipelineMessage | None = None

    def describe(self) -> str:
        target = self.agent.value if self.agent else "FinishWorkflow"
        labels = {
            "request": "honour the request",
            "step": "next planned step",
            "retry": "retry after a failure",
            "finish": "finish and answer",
        }
        return f"- {target}: {labels[self.kind]}. {self.reason}"


@dataclass(frozen=True)
class OrchestratorDecision:
    option: Option
    reason: str
    source: DecisionSource
    options: tuple[Option, ...] = ()

    @property
    def agent(self) -> PipelineAgent | None:
        return self.option.agent

    @property
    def finished(self) -> bool:
        return self.option.kind == "finish"


def request_key(message: PipelineMessage) -> str:
    return f"{message.sender.value}>{message.receiver.value}"


def build_options(
    *,
    plan: Sequence[PipelineAgent],
    completed: Sequence[PipelineAgent],
    steps_taken: int,
    max_steps: int,
    pending: Sequence[PipelineMessage] = (),
    last_report: PipelineMessage | None = None,
    retry_counts: Mapping[str, int] | None = None,
    request_counts: Mapping[str, int] | None = None,
    max_peer_requests: int = 1,
    max_retries: int = 1,
) -> list[Option]:
    """What the Orchestrator may do now; the first option is the rules'
    choice."""
    if steps_taken >= max_steps:
        return [
            Option(
                "finish",
                None,
                "Tổng hợp câu trả lời.",
                "Đã dùng hết số bước điều phối cho phép; trả lời với kết quả hiện có.",
            )
        ]
    retry_counts = retry_counts or {}
    request_counts = request_counts or {}
    options: list[Option] = []
    for message in pending:
        if (
            message.receiver in plan
            and request_counts.get(request_key(message), 0) < max_peer_requests
        ):
            options.append(
                Option(
                    "request",
                    message.receiver,
                    f"Theo đề nghị của {message.sender.value}: {message.content}"[:1_000],
                    f"{message.sender.value} đề nghị: {message.content}"[:400],
                    request=message,
                )
            )
    step = next_step(plan, completed)
    if step is not None:
        options.append(
            Option(
                "step",
                step,
                STEP_TASKS[step],
                "Bước tiếp theo trong kế hoạch.",
            )
        )
    failed = (
        last_report is not None
        and last_report.status == ReportStatus.FAILED
        and last_report.sender in plan
    )
    if (
        failed
        and last_report is not None
        and retry_counts.get(last_report.sender.value, 0) < max_retries
        and last_report.sender != step
    ):
        options.append(
            Option(
                "retry",
                last_report.sender,
                STEP_TASKS.get(last_report.sender, "Thử lại."),
                f"{last_report.sender.value} vừa thất bại: {last_report.content}"[:400],
            )
        )
    weak = last_report is not None and last_report.status in (
        ReportStatus.NO_RESULTS,
        ReportStatus.FAILED,
    )
    if step is None or weak:
        options.append(
            Option(
                "finish",
                None,
                "Tổng hợp câu trả lời.",
                "Mọi bước trong kế hoạch đã hoàn thành."
                if step is None and plan
                else "Yêu cầu không cần agent xử lý; trả lời trực tiếp."
                if not plan
                else "Kết quả vừa báo không dùng được; có thể dừng và trả lời ngay.",
            )
        )
    return options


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
        mode: OrchestratorMode = "llm",
        max_peer_requests: int = 1,
        max_retries: int = 1,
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
        self._decision_llm = llm if mode == "llm" else None
        self._timeout_seconds = timeout_seconds
        self._max_steps = max_steps
        self._max_peer_requests = max_peer_requests
        self._max_retries = max_retries

    @property
    def max_peer_requests(self) -> int:
        return self._max_peer_requests

    @property
    def max_steps(self) -> int:
        return self._max_steps

    # ------------------------------------------------------------------
    # Understanding the request
    # ------------------------------------------------------------------
    async def analyze(self, context: RequestContext) -> RequestAnalysis:
        message = context.message.strip() or (
            DEFAULT_CV_REQUEST if context.has_cv else ""
        )
        context = RequestContext(
            message=message,
            has_cv=context.has_cv,
            history=context.history,
            previous_jobs=context.previous_jobs,
            previous=context.previous,
            approved_letters=context.approved_letters,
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
        values = draft.model_dump(exclude={"job_refs"})
        if UserGoal.CRITIQUE in draft.goals:
            values["critique_aspect"] = draft.critique_aspect or rule_critique_aspect(
                message, context.previous
            )
            values["critique"] = (draft.critique or message)[:400]
            values["claimed_skills"] = draft.claimed_skills or rule_claimed_skills(
                message, context.previous
            )
        else:
            values.update(critique_aspect=None, critique=None, claimed_skills=[])
        return RequestAnalysis(
            **values,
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
                "previous_answer": format_previous_answer(context.previous),
                "previous_jobs": format_previous_jobs(context.previous_jobs),
                "approved_letters": format_approved_letters(context.approved_letters),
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

    # ------------------------------------------------------------------
    # Who works next
    # ------------------------------------------------------------------
    async def decide(
        self,
        *,
        plan: Sequence[PipelineAgent],
        completed: Sequence[PipelineAgent],
        steps_taken: int,
        request: str = "",
        pending: Sequence[PipelineMessage] = (),
        last_report: PipelineMessage | None = None,
        retry_counts: Mapping[str, int] | None = None,
        request_counts: Mapping[str, int] | None = None,
    ) -> OrchestratorDecision:
        options = build_options(
            plan=plan,
            completed=completed,
            steps_taken=steps_taken,
            max_steps=self._max_steps,
            pending=pending,
            last_report=last_report,
            retry_counts=retry_counts,
            request_counts=request_counts,
            max_peer_requests=self._max_peer_requests,
            max_retries=self._max_retries,
        )
        default = options[0]
        if self._decision_llm is None or len(options) < 2:
            return OrchestratorDecision(
                option=default,
                reason=default.reason,
                source=DecisionSource.POLICY,
                options=tuple(options),
            )

        agents = {option.agent for option in options if option.agent is not None}

        def tools() -> list[ToolSpec]:
            specs = []
            if agents:
                specs.append(ToolSpec(HandoffToAgent))
            if any(option.kind == "finish" for option in options):
                specs.append(ToolSpec(FinishWorkflow))
            return specs

        def policy(available, steps):
            if default.kind == "finish":
                return "FinishWorkflow", FinishWorkflow(reason=default.reason)
            assert default.agent is not None
            return "HandoffToAgent", HandoffToAgent(
                agent=default.agent, reason=default.reason
            )

        outcome = await run_tool_loop(
            llm=self._decision_llm,
            system_prompt=ORCHESTRATOR_DECIDE_SYSTEM_PROMPT,
            task=ORCHESTRATOR_DECIDE_TASK_TEMPLATE.format(
                request=request[:500] or "(none)",
                plan=", ".join(step.value for step in plan) or "(none)",
                done=", ".join(step.value for step in completed) or "(none)",
                report=(
                    f"{last_report.sender.value} "
                    f"[{last_report.status.value if last_report.status else '-'}]: "
                    f"{last_report.content[:400]}"
                    if last_report is not None
                    else "(none)"
                ),
                options="\n".join(option.describe() for option in options),
                steps_taken=steps_taken,
                max_steps=self._max_steps,
            ),
            tools=tools,
            policy=policy,
            max_steps=1,
            timeout_seconds=self._timeout_seconds,
            agent_name=PipelineAgent.ORCHESTRATOR.value,
            # HandoffToAgent alone is still a choice between agents.
            min_choices=1,
        )
        args = outcome.args
        if isinstance(args, FinishWorkflow):
            chosen = next(option for option in options if option.kind == "finish")
        else:
            matching = [option for option in options if option.agent == args.agent]
            if not matching:
                logger.warning(
                    "Orchestrator LLM chose an agent that is not an option",
                    extra={"agent": args.agent.value},
                )
                return OrchestratorDecision(
                    option=default,
                    reason=default.reason,
                    source=DecisionSource.FALLBACK,
                    options=tuple(options),
                )
            chosen = matching[0]
        return OrchestratorDecision(
            option=chosen,
            reason=args.reason,
            source=outcome.source,
            options=tuple(options),
        )

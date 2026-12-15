"""What makes a component an agent here, checked one criterion at a time.

1. Goal: it owns one goal and reports whether it reached it.
2. Decision: an LLM picks the next action with a tool call whenever at least
   two actions are possible (otherwise there is nothing to decide).
3. Action: actions are tools or messages to other agents.
4. Loop: it observes each action's result and decides again, within a step
   budget, until a terminal action; when the LLM fails, the agent's rules
   take over so a turn always ends, and every step records who decided.

The decisive check for "an agent, not an LLM call": the same agent takes
different actions when it observes different situations, and an LLM can
drive those actions through tool calls.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel

from app.agents.base import ActionRejected, ToolSpec, run_tool_loop
from app.agents.career_advisor_agent import CareerAdvisorAgent, CareerContext
from app.agents.cover_letter_writer_agent import CoverLetterWriterAgent, LetterContext
from app.agents.cv_agent import CVAgent
from app.agents.matching_agent import MatchingAgent, MatchingContext
from app.agents.orchestrator_agent import (
    OrchestratorAgent,
    RequestContext,
    build_options,
    plan_steps,
    rule_analysis,
    runnable_goals,
)
from app.agents.reviewer_agent import ReviewerAgent, ReviewerView
from app.schemas.agent_protocol import DecisionSource, MessageKind, ReportStatus
from app.schemas.recommendation import (
    CritiqueAspect,
    CVEvidenceAnswer,
    FinalRecommendation,
    FoundJob,
    JobMatchOutcome,
    JobPosting,
    MatchOutcomeStatus,
    MissingInput,
    PipelineAgent,
    PipelineMessage,
    ReviewTarget,
    SkillDemand,
    UserGoal,
)
from app.tools.candidate_profiler import CandidateProfiler
from app.tools.jd_parser import JDParser
from tests.conftest import (
    FakeCoverLetterService,
    FakeCVRepository,
    FakeJobMatchingService,
    ScriptedToolLLM,
    ai_tool_calls,
    make_cv_profile,
    make_match_result,
    tool_call,
)
from tests.workflow_kit import FlaggedLetters, rich_job

A = PipelineAgent


# --------------------------------------------------------------------------
# The shared loop (criteria 2-4)
# --------------------------------------------------------------------------
class Look(BaseModel):
    """Look at something."""

    target: str


class Done(BaseModel):
    """End the turn."""

    reason: str


def tools_with_look(observations: list[str]):
    async def look(action: Look) -> str:
        observations.append(action.target)
        if action.target == "forbidden":
            raise ActionRejected("not allowed")
        return f"saw {action.target}"

    return lambda: [ToolSpec(Look, look), ToolSpec(Done)]


def policy_done(available, steps):
    return "Done", Done(reason="rules")


async def test_loop_01_the_llm_chooses_actions_and_sees_each_observation():
    llm = ScriptedToolLLM(
        [
            ai_tool_calls(tool_call("Look", target="the CV")),
            ai_tool_calls(tool_call("Done", call_id="call-2", reason="enough")),
        ]
    )
    seen: list[str] = []

    outcome = await run_tool_loop(
        llm=llm,
        system_prompt="s",
        task="t",
        tools=tools_with_look(seen),
        policy=policy_done,
        max_steps=4,
    )

    assert outcome.action == "Done" and outcome.args.reason == "enough"
    assert [step.action for step in outcome.steps] == ["Look", "Done"]
    assert {step.source for step in outcome.steps} == {DecisionSource.LLM}
    assert seen == ["the CV"]
    # The observation is returned to the LLM as the tool result.
    second_call = llm.calls[1]
    assert second_call[-1].type == "tool" and second_call[-1].content == "saw the CV"


async def test_loop_02_one_possible_action_needs_no_llm():
    llm = ScriptedToolLLM([])

    outcome = await run_tool_loop(
        llm=llm,
        system_prompt="s",
        task="t",
        tools=lambda: [ToolSpec(Done)],
        policy=policy_done,
        max_steps=2,
    )

    assert llm.calls == [] and outcome.source == DecisionSource.POLICY


async def test_loop_03_a_single_tool_with_several_targets_can_still_be_an_llm_choice():
    llm = ScriptedToolLLM([ai_tool_calls(tool_call("Done", reason="llm"))])

    outcome = await run_tool_loop(
        llm=llm,
        system_prompt="s",
        task="t",
        tools=lambda: [ToolSpec(Done)],
        policy=policy_done,
        max_steps=1,
        min_choices=1,
    )

    assert len(llm.calls) == 1 and outcome.source == DecisionSource.LLM


@pytest.mark.parametrize(
    "response",
    [
        ConnectionError("provider down"),
        ai_tool_calls(tool_call("Teleport", where="moon")),  # not an action
        ai_tool_calls(tool_call("Look")),  # invalid arguments
        "plain text instead of a tool call",
    ],
)
async def test_loop_04_a_failed_llm_decision_falls_back_to_the_rules(response):
    from langchain_core.messages import AIMessage

    if isinstance(response, str):
        response = AIMessage(content=response)
    llm = ScriptedToolLLM([response])

    outcome = await run_tool_loop(
        llm=llm,
        system_prompt="s",
        task="t",
        tools=tools_with_look([]),
        policy=policy_done,
        max_steps=3,
    )

    assert outcome.action == "Done"
    assert outcome.source == DecisionSource.FALLBACK
    assert len(llm.calls) == 1  # the rules decide the rest of the turn


async def test_loop_05_a_rejected_action_is_observed_and_the_loop_goes_on():
    llm = ScriptedToolLLM(
        [
            ai_tool_calls(tool_call("Look", target="forbidden")),
            ai_tool_calls(tool_call("Done", call_id="call-2", reason="ok")),
        ]
    )

    outcome = await run_tool_loop(
        llm=llm,
        system_prompt="s",
        task="t",
        tools=tools_with_look([]),
        policy=policy_done,
        max_steps=3,
    )

    assert outcome.steps[0].observation == "Rejected: not allowed"
    assert outcome.action == "Done"


async def test_loop_06_the_last_step_only_offers_actions_that_end_the_turn():
    def policy_look(available, steps):
        names = {spec.name for spec in available}
        if "Look" in names:
            return "Look", Look(target="more")
        return "Done", Done(reason="budget")

    outcome = await run_tool_loop(
        llm=None,
        system_prompt="s",
        task="t",
        tools=tools_with_look([]),
        policy=policy_look,
        max_steps=3,
    )

    assert [step.action for step in outcome.steps] == ["Look", "Look", "Done"]


class Finish(BaseModel):
    """End the turn on a target."""

    target: str


def only_ok(action: Finish) -> None:
    if action.target != "ok":
        raise ActionRejected("only ok can end the turn")


async def test_loop_07_a_rejected_end_of_turn_is_observed_and_chosen_again():
    llm = ScriptedToolLLM(
        [
            ai_tool_calls(tool_call("Finish", target="bad")),
            ai_tool_calls(tool_call("Finish", call_id="call-2", target="ok")),
        ]
    )

    outcome = await run_tool_loop(
        llm=llm,
        system_prompt="s",
        task="t",
        tools=lambda: [ToolSpec(Finish, check=only_ok)],
        policy=lambda available, steps: ("Finish", Finish(target="ok")),
        max_steps=3,
        min_choices=1,
    )

    assert [step.action for step in outcome.steps] == ["Finish", "Finish"]
    assert outcome.steps[0].observation == "Rejected: only ok can end the turn"
    assert outcome.args.target == "ok" and outcome.source == DecisionSource.LLM
    assert llm.calls[1][-1].type == "tool"  # the LLM saw why


async def test_loop_08_on_the_last_step_the_rules_end_a_rejected_turn():
    llm = ScriptedToolLLM([ai_tool_calls(tool_call("Finish", target="bad"))])

    outcome = await run_tool_loop(
        llm=llm,
        system_prompt="s",
        task="t",
        tools=lambda: [ToolSpec(Finish, check=only_ok)],
        policy=lambda available, steps: ("Finish", Finish(target="ok")),
        max_steps=1,
        min_choices=1,
    )

    assert outcome.args.target == "ok"
    assert outcome.source == DecisionSource.FALLBACK


# --------------------------------------------------------------------------
# Same agent, different observation -> different action
# --------------------------------------------------------------------------
def parsed_jobs(count: int = 3):
    return JDParser().parse_many(
        [
            FoundJob(job=JobPosting.from_normalized(rich_job(i)), search_round=1, search_rank=i + 1)
            for i in range(count)
        ]
    )


def matching_context(parsed, **overrides: Any) -> MatchingContext:
    values: dict[str, Any] = {
        "cv_profile": make_cv_profile(),
        "parsed_jobs": parsed,
        "outcomes": {},
        "targets": parsed,
        "can_request_search": True,
        "search_queries": ["Backend Developer Python", "Backend Developer"],
        "used_queries": ["Backend Developer Python"],
    }
    values.update(overrides)
    return MatchingContext(**values)


def cv_answers(found: bool):
    questions: list[tuple[str, list[str]]] = []

    async def ask(question: str, terms: list[str]):
        questions.append((question, terms))
        answer = CVEvidenceAnswer(
            found=found,
            answer="Có." if found else "Không thấy.",
            evidence=["skills: Docker"] if found else [],
        )
        return answer, make_cv_profile()

    return ask, questions


async def test_agent_01_matching_acts_on_what_it_observes():
    parsed = parsed_jobs()
    ids = [item.job.job_id for item in parsed]

    # (a) The best job misses a technical requirement: ask the CV Agent.
    scorer = FakeJobMatchingService()
    scorer.scores = {ids[0]: 75, ids[1]: 70, ids[2]: 65}
    scorer.missing = {ids[0]: ["Docker"]}
    ask, questions = cv_answers(found=True)
    run_a = await MatchingAgent(scorer=scorer).run(matching_context(parsed), ask_cv=ask)

    # (b) Every job fits poorly: ask the Job Search Agent for others.
    scorer = FakeJobMatchingService()
    scorer.scores = dict.fromkeys(ids, 40)
    run_b = await MatchingAgent(scorer=scorer).run(matching_context(parsed), ask_cv=None)

    # (c) The jobs fit and nothing is missing: finish.
    run_c = await MatchingAgent(scorer=FakeJobMatchingService()).run(
        matching_context(parsed), ask_cv=None
    )

    assert [s.action for s in run_a.outcome.steps] == ["AskCVAgent", "FinishMatching"]
    assert questions[0][1] == ["Docker"]
    assert run_b.outcome.action == "RequestNewSearch"
    assert run_b.search_request.query == "Backend Developer"
    assert [s.action for s in run_c.outcome.steps] == ["FinishMatching"]


async def test_agent_02_matching_llm_choice_is_checked_before_it_is_carried_out():
    parsed = parsed_jobs()
    ids = [item.job.job_id for item in parsed]
    scorer = FakeJobMatchingService()
    scorer.missing = {ids[0]: ["Docker"]}
    llm = ScriptedToolLLM(
        [
            ai_tool_calls(
                tool_call("AskCVAgent", job_ref="J9", requirement="Docker", question="?")
            ),
            ai_tool_calls(tool_call("FinishMatching", call_id="call-2", reason="ok")),
        ]
    )
    ask, questions = cv_answers(found=True)

    run = await MatchingAgent(scorer=scorer, llm=llm).run(
        matching_context(parsed, can_request_search=False), ask_cv=ask
    )

    assert run.outcome.steps[0].observation.startswith("Rejected: J9")
    assert questions == []  # the CV Agent was never asked about a job that does not exist
    assert {tool.__name__ for tool in llm.bound_tools} == {"AskCVAgent", "FinishMatching"}


async def test_agent_03_the_cv_agent_cannot_cite_evidence_its_search_did_not_return():
    llm = ScriptedToolLLM(
        [
            ai_tool_calls(
                tool_call(
                    "AnswerQuestion",
                    found=True,
                    evidence=["5 năm Kubernetes tại Google"],
                    answer="Có, ứng viên có Kubernetes.",
                )
            )
        ]
    )
    agent = CVAgent(
        cv_repository=FakeCVRepository(), profiler=CandidateProfiler(llm=None), llm=llm
    )

    result = await agent.answer(
        cv_id=None,
        profile=make_cv_profile(),
        question="CV có Kubernetes không?",
        terms=["Kubernetes"],
        asker=A.MATCHING,
    )

    # Searching came first (the only action before any search), then the LLM
    # answered; the invented evidence was not accepted.
    assert [s.action for s in result.outcome.steps] == ["SearchCV", "AnswerQuestion"]
    assert result.outcome.steps[0].source == DecisionSource.POLICY
    assert result.answer.found is False and result.answer.evidence == []


async def test_agent_04_career_advisor_checks_demand_before_ranking_priorities():
    asked: list[list[str]] = []

    async def demand(skills: list[str], reason: str):
        asked.append(skills)
        counts = {"Kubernetes": 2, "AWS": 9}
        return [SkillDemand(skill=s, jobs=counts.get(s, 0), query=s) for s in skills]

    from tests.conftest import FakeCareerAdviceService

    planner = FakeCareerAdviceService()
    context = CareerContext(
        request="Nên học gì?",
        cv_profile=make_cv_profile(),
        market_skills=["Kubernetes", "AWS"],
    )
    with_market = await CareerAdvisorAgent(planner=planner).run(context, ask_demand=demand)
    without = await CareerAdvisorAgent(planner=planner).run(context, ask_demand=None)

    assert [s.action for s in with_market.outcome.steps] == ["CheckMarketDemand", "WritePlan"]
    assert asked == [["Kubernetes", "AWS"]]
    assert with_market.priority == ["AWS", "Kubernetes"]  # by demand, not by list order
    assert [s.action for s in without.outcome.steps] == ["WritePlan"]
    assert without.demand == []


async def test_agent_05_cover_letter_writer_revises_only_a_flagged_letter():
    job = JobPosting.from_normalized(rich_job(1))
    context = LetterContext(cv_profile=make_cv_profile(), job=job, request="Viết thư")

    flagged = await CoverLetterWriterAgent(drafter=FlaggedLetters()).run(context, ask_cv=None)
    clean = await CoverLetterWriterAgent(drafter=FakeCoverLetterService()).run(
        context, ask_cv=None
    )
    no_job = await CoverLetterWriterAgent(drafter=FakeCoverLetterService()).run(
        LetterContext(cv_profile=make_cv_profile(), job=None, request="Viết thư"),
        ask_cv=None,
    )

    assert [s.action for s in flagged.outcome.steps] == ["ReviseLetter", "FinishLetter"]
    assert flagged.drafts == 2 and flagged.letter.grounding_warnings == []
    assert [s.action for s in clean.outcome.steps] == ["FinishLetter"]
    assert clean.drafts == 1
    assert no_job.error == "NO_TARGET_JOB" and no_job.letter is None


# --------------------------------------------------------------------------
# Reviewer: looks before it decides, asks the user when results are weak
# --------------------------------------------------------------------------
def reviewer_view(scores, *, remaining: int = 1, jobs: int | None = None, missing=None):
    parsed = parsed_jobs(len(scores) if jobs is None else jobs)
    outcomes = [
        JobMatchOutcome(
            job_id=item.job.job_id,
            status=MatchOutcomeStatus.SUCCESS,
            match=make_match_result(score, job_id=item.job.job_id, missing=missing),
        )
        for item, score in zip(parsed, scores, strict=False)
    ]
    return ReviewerView(
        round=1,
        completeness=None,
        candidate=None,
        search_rounds=[],
        parsed_jobs=parsed,
        outcomes=outcomes,
        remaining=dict.fromkeys(ReviewTarget, remaining),
        plan=[A.CV, A.JOB_SEARCH, A.MATCHING, A.REVIEWER],
        request="Gợi ý việc phù hợp với CV",
    )


async def test_agent_06_reviewer_inspects_a_match_before_sending_it_back():
    view = reviewer_view([72, 70, 68], missing=["Docker"])
    llm = ScriptedToolLLM(
        [
            ai_tool_calls(tool_call("InspectMatch", job_ref="J1")),
            ai_tool_calls(
                tool_call(
                    "RequestRevision",
                    call_id="call-2",
                    target="matching_agent",
                    reason="J1 thiếu Docker nhưng điểm vẫn cao, chấm lại.",
                    job_refs=["J1"],
                )
            ),
        ]
    )

    decision = await ReviewerAgent(llm=llm).review(view)

    assert [step["action"] for step in decision.trace] == ["InspectMatch", "RequestRevision"]
    assert {step["source"] for step in decision.trace} == {"llm"}
    assert not decision.approved and decision.target == ReviewTarget.MATCHING
    assert decision.job_ids == [view.parsed_jobs[0].job.job_id]
    # What the Reviewer saw: the requirement-by-requirement evidence.
    observation = llm.calls[1][-1].content
    assert "] Docker -> no CV evidence" in observation and "score 72" in observation
    assert decision.checks and decision.checks[0].startswith("Xem so khớp J1")


async def test_agent_07_reviewer_cannot_send_back_an_agent_that_is_not_allowed():
    view = reviewer_view([72, 70, 68])  # complete CV: nothing to re-read
    llm = ScriptedToolLLM(
        [
            ai_tool_calls(
                tool_call("RequestRevision", target="cv_agent", reason="Đọc lại CV.")
            ),
            ai_tool_calls(
                tool_call("ApproveRecommendation", call_id="call-2", reason="Kết quả ổn.")
            ),
        ]
    )

    decision = await ReviewerAgent(llm=llm).review(view)

    assert decision.approved and decision.source == DecisionSource.LLM
    rejected = llm.calls[1][-1].content
    assert rejected.startswith("Rejected: cv_agent cannot be sent back now")


async def test_agent_08_reviewer_checks_with_the_cv_agent_then_asks_the_user():
    view = reviewer_view([42, 38, 30], remaining=0, missing=["Kubernetes"])
    asked: list[tuple[str, list[str]]] = []

    async def ask_cv(question: str, terms: list[str]):
        asked.append((question, terms))
        return CVEvidenceAnswer(found=False, answer="CV không có Kubernetes."), make_cv_profile()

    llm = ScriptedToolLLM(
        [
            ai_tool_calls(
                tool_call(
                    "AskCVAgent", question="CV có Kubernetes không?", terms=["Kubernetes"]
                )
            ),
            ai_tool_calls(
                tool_call(
                    "AskUserToClarify",
                    call_id="call-2",
                    question="Bạn có muốn mình tìm việc Backend không yêu cầu Kubernetes không?",
                    reason="Các việc đều cần Kubernetes mà CV không có.",
                )
            ),
        ]
    )

    decision = await ReviewerAgent(llm=llm).review(view, ask_cv=ask_cv)

    assert asked == [("CV có Kubernetes không?", ["Kubernetes"])]
    assert decision.approved and decision.source == DecisionSource.LLM
    assert decision.user_question.startswith("Bạn có muốn mình tìm việc Backend")
    names = {tool.__name__ for tool in llm.bound_tools}
    assert {"AskUserToClarify", "ApproveRecommendation"} <= names
    assert "RequestRevision" not in names  # no retry left


async def test_agent_09_without_an_llm_weak_results_get_a_question_by_rule():
    reviewer = ReviewerAgent()

    low = await reviewer.review(reviewer_view([45, 40, 30], remaining=0))
    none_found = await reviewer.review(reviewer_view([], remaining=0, jobs=0))
    good = await reviewer.review(reviewer_view([80, 75, 72], remaining=0))

    assert low.approved and low.source == DecisionSource.POLICY
    assert "phù hợp ở mức thấp (cao nhất 45/100" in low.user_question
    assert none_found.approved and "mở rộng tiêu chí" in none_found.user_question
    assert good.approved and good.user_question is None
    assert [step["action"] for step in low.trace] == ["AskUserToClarify"]
    assert [step["action"] for step in good.trace] == ["ApproveRecommendation"]


# --------------------------------------------------------------------------
# Orchestrator: planning and choice points
# --------------------------------------------------------------------------
def message(seq, sender, receiver, kind, status=None, content="x"):
    return PipelineMessage(
        seq=seq, sender=sender, receiver=receiver, kind=kind, content=content, status=status
    )


def test_orch_01_plans_follow_the_goals_and_the_inputs_available():
    assert plan_steps([UserGoal.RECOMMEND_JOBS], has_cv=True) == [
        A.CV, A.JOB_SEARCH, A.MATCHING, A.REVIEWER
    ]
    assert plan_steps([UserGoal.SEARCH_JOBS], has_cv=False) == [A.JOB_SEARCH, A.REVIEWER]
    assert plan_steps([UserGoal.GENERAL], has_cv=True) == []
    critique = [UserGoal.CRITIQUE]
    assert plan_steps(critique, has_cv=True, critique_aspect=CritiqueAspect.JOB_FIT) == [
        A.CV, A.MATCHING, A.REVIEWER
    ]
    assert plan_steps(
        critique, has_cv=True, critique_aspect=CritiqueAspect.CAREER_PLAN
    ) == [A.CV, A.CAREER_ADVISOR, A.REVIEWER]
    goals, missing = runnable_goals(
        critique, has_cv=True, has_target_job=False, has_topic=False, has_previous=False
    )
    assert goals == [] and missing == [MissingInput.PREVIOUS_RESULT]


def test_orch_02_options_put_an_agents_request_first_and_finish_when_weak():
    plan = [A.CV, A.JOB_SEARCH, A.MATCHING, A.REVIEWER]
    done = [A.CV, A.JOB_SEARCH, A.MATCHING]
    request = message(9, A.MATCHING, A.JOB_SEARCH, MessageKind.FEEDBACK)

    options = build_options(plan=plan, completed=done, steps_taken=4, max_steps=30,
                            pending=[request])
    assert [(o.kind, o.agent) for o in options] == [
        ("request", A.JOB_SEARCH), ("step", A.REVIEWER)
    ]
    # The pair already used its request: only the plan is left.
    options = build_options(plan=plan, completed=done, steps_taken=4, max_steps=30,
                            pending=[request],
                            request_counts={"matching_agent>job_search_agent": 1})
    assert [o.kind for o in options] == ["step"]
    # A search that found nothing: the Orchestrator may stop early.
    nothing = message(5, A.JOB_SEARCH, A.ORCHESTRATOR, MessageKind.RESULT,
                      status=ReportStatus.NO_RESULTS)
    options = build_options(plan=plan, completed=[A.CV, A.JOB_SEARCH], steps_taken=3,
                            max_steps=30, last_report=nothing)
    assert [o.kind for o in options] == ["step", "finish"]
    # The step budget is a hard stop.
    assert [o.kind for o in build_options(plan=plan, completed=[], steps_taken=30,
                                          max_steps=30)] == ["finish"]


async def test_orch_03_the_llm_decides_only_at_a_real_choice():
    llm = ScriptedToolLLM([ai_tool_calls(tool_call("FinishWorkflow", reason="stop"))])
    llm.with_structured_output = lambda *a, **k: None  # analysis is not used here
    orchestrator = OrchestratorAgent(llm=llm)
    plan = [A.JOB_SEARCH, A.REVIEWER]

    single = await orchestrator.decide(plan=plan, completed=[], steps_taken=1)
    nothing = message(3, A.JOB_SEARCH, A.ORCHESTRATOR, MessageKind.RESULT,
                      status=ReportStatus.NO_RESULTS)
    choice = await orchestrator.decide(plan=plan, completed=[A.JOB_SEARCH], steps_taken=2,
                                       last_report=nothing)

    assert single.agent == A.JOB_SEARCH and single.source == DecisionSource.POLICY
    assert choice.finished and choice.source == DecisionSource.LLM
    assert choice.reason == "stop" and len(llm.calls) == 1


async def test_orch_04_a_critique_is_recognised_only_when_there_is_an_answer_to_dispute():
    from tests.conftest import FakeCVAnalysisService

    review = await FakeCVAnalysisService().analyze(None)
    empty = FinalRecommendation(headline="h", answer="a", generated_by="rules")
    reviewed = empty.model_copy(update={"cv_review": review})
    claim = "Nhận xét CV chưa đúng, tôi có Docker mà"

    def analyse(text, previous):
        return rule_analysis(RequestContext(message=text, has_cv=True, previous=previous))

    disputed = analyse(claim, reviewed)
    assert disputed.goals == [UserGoal.CRITIQUE]
    assert disputed.critique_aspect == CritiqueAspect.CV_REVIEW
    assert disputed.claimed_skills == ["Docker"]
    # No earlier answer, or nothing in it the words could dispute.
    assert UserGoal.CRITIQUE not in analyse(claim, None).goals
    assert UserGoal.CRITIQUE not in analyse(claim, empty).goals
    # "Sài Gòn" folds to "sai gon": a place, not "sai" (wrong).
    assert UserGoal.CRITIQUE not in analyse("Tìm việc ở Sài Gòn", reviewed).goals

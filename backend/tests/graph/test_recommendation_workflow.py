"""The job assistant workflow end to end: the Orchestrator analyses the
message, plans which agents work on it and dispatches them; every agent
reports back; the Reviewer sends work back with feedback before the answer.

The real graph, nodes and agents are used. The job store and the LLM tools
are fakes and no agent has an LLM, so every decision here comes from the
agents' rules (``DecisionSource.POLICY``). Exchanges between agents and the
LLM decisions are tested in ``test_agent_interactions.py``.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from app.schemas.agent_protocol import MessageKind, ReportStatus
from app.schemas.recommendation import (
    AgentStepStatus,
    MissingInput,
    PipelineAgent,
    RecommendationRunData,
    RecommendationRunStatus,
    UserGoal,
)
from app.services.recommendation import RecommendationRunService
from tests.conftest import make_cv_profile
from tests.workflow_kit import (
    CV_ID,
    PASTED_JD,
    RECOMMEND,
    FakeReparser,
    FlakyMatching,
    JobStore,
    MemoryRunRepository,
    Workflow,
    find,
    flow,
    one,
    rich_job,
    thin_job,
    wait_for,
    workers_that_ran,
)

A = PipelineAgent
K = MessageKind


# --------------------------------------------------------------------------
# One pass: every planned agent once, the Reviewer approves
# --------------------------------------------------------------------------
async def test_rw_01_recommendation_runs_the_planned_agents_in_order():
    jobs = [rich_job(i) for i in range(5)]
    workflow = Workflow(store=JobStore(jobs))
    for score, job in zip((55.0, 91.0, 72.0, 40.0, 80.0), jobs, strict=True):
        workflow.matching.scores[job.job_id] = score

    state = await workflow.run()

    assert flow(state) == [
        ("user", "orchestrator_agent", "task"),
        ("orchestrator_agent", "user", "inform"),
        ("orchestrator_agent", "cv_agent", "task"),
        ("cv_agent", "orchestrator_agent", "result"),
        ("orchestrator_agent", "job_search_agent", "task"),
        ("job_search_agent", "orchestrator_agent", "result"),
        ("orchestrator_agent", "matching_agent", "task"),
        ("matching_agent", "orchestrator_agent", "result"),
        ("orchestrator_agent", "reviewer_agent", "task"),
        ("reviewer_agent", "orchestrator_agent", "result"),
        ("orchestrator_agent", "user", "final"),
    ]
    # The Orchestrator tells the user what it understood and its plan.
    inform = state["messages"][1]
    assert inform.data["goals"] == ["recommend_jobs"]
    assert inform.data["plan"] == [
        "cv_agent",
        "job_search_agent",
        "matching_agent",
        "reviewer_agent",
    ]
    # Every report answers the task that started it.
    by_seq = {m.seq: m for m in state["messages"]}
    for report in find(state, receiver=A.ORCHESTRATOR, kind=K.RESULT):
        task = by_seq[report.reply_to]
        assert task.kind == K.TASK and task.receiver == report.sender
    result = state["final_recommendation"]
    assert [job.overall_score for job in result.recommended_jobs] == [91, 80, 72, 55, 40]
    assert result.goals == [UserGoal.RECOMMEND_JOBS]
    assert one(state, kind=K.FINAL).data["reason"]


async def test_rw_02_without_llm_every_decision_is_recorded_as_policy():
    state = await Workflow().run()

    for agent in (A.CV, A.MATCHING):
        report = one(state, sender=agent, kind=K.RESULT)
        assert report.data["decisions"], agent
        assert {step["source"] for step in report.data["decisions"]} == {"policy"}
    tasks = find(state, sender=A.ORCHESTRATOR, kind=K.TASK)
    assert {task.data["source"] for task in tasks} == {"policy"}


async def test_rw_03_search_without_cv_skips_the_cv_and_matching_agents():
    workflow = Workflow()

    state = await workflow.run("Tìm việc Python ở Hà Nội", cv_id=None)

    assert workers_that_ran(state) == [A.JOB_SEARCH, A.REVIEWER]
    assert state["plan"] == [A.JOB_SEARCH, A.REVIEWER]
    assert workflow.store.requests[0].query.startswith("Tìm việc Python")
    result = state["final_recommendation"]
    assert result.job_listings and not result.recommended_jobs


async def test_rw_04_missing_inputs_are_asked_for_instead_of_running_agents():
    state = await Workflow().run("Viết thư ứng tuyển giúp mình", cv_id=None)

    assert workers_that_ran(state) == []
    inform = state["messages"][1]
    assert inform.status == ReportStatus.NEEDS_INPUT
    assert inform.data["missing_inputs"] == ["cv", "job_description"]
    assert "CV" in state["final_recommendation"].answer


async def test_rw_05_a_greeting_is_answered_directly():
    state = await Workflow().run("Xin chào", cv_id=None)

    assert workers_that_ran(state) == []
    assert state["final_recommendation"].goals == [UserGoal.GENERAL]


async def test_rw_06_a_pasted_job_description_is_matched_without_a_search():
    workflow = Workflow()

    state = await workflow.run("Mình có hợp với JD này không?\n" + PASTED_JD)

    assert state["plan"] == [A.CV, A.MATCHING, A.REVIEWER]
    assert workflow.store.requests == []
    assert [item.job.title for item in workflow.matching.inputs] == [
        state["target_jobs"][0].title
    ]
    assert len(state["final_recommendation"].recommended_jobs) == 1


# --------------------------------------------------------------------------
# Reviewer feedback loops (Reviewer -> agent -> Orchestrator -> Reviewer)
# --------------------------------------------------------------------------
async def test_rw_07_reviewer_sends_job_search_back_when_jds_lack_data():
    store = JobStore([thin_job(i) for i in range(3)], [rich_job(i) for i in range(10, 14)])
    workflow = Workflow(store=store)

    state = await workflow.run()

    feedback = one(state, sender=A.REVIEWER, receiver=A.JOB_SEARCH, kind=K.FEEDBACK)
    assert feedback.data["issues"][0]["code"] == "too_few_usable_jds"
    # The Job Search Agent answers the feedback, not the original task.
    second = find(state, sender=A.JOB_SEARCH, kind=K.RESULT)[-1]
    assert second.reply_to == feedback.seq and second.data["round"] == 2
    assert len(store.requests) == 2
    assert len(state["final_recommendation"].recommended_jobs) == 4
    assert state["reviews"][-1].approved


async def test_rw_08_reviewer_sends_matching_back_for_failed_matches():
    jobs = [rich_job(i) for i in range(3)]
    matching = FlakyMatching()
    matching.fail_once.add(jobs[1].job_id)
    workflow = Workflow(store=JobStore(jobs), matching=matching)

    state = await workflow.run()

    feedback = one(state, sender=A.REVIEWER, receiver=A.MATCHING, kind=K.FEEDBACK)
    assert feedback.data["job_ids"] == [jobs[1].job_id]
    # Only the failed job is matched again, with the Reviewer's feedback.
    assert [job_id for job_id, _ in matching.feedback] == [jobs[1].job_id]
    assert len(state["final_recommendation"].recommended_jobs) == 3


async def test_rw_09_reviewer_asks_the_cv_agent_to_reread_an_incomplete_cv():
    incomplete = make_cv_profile(educations=[])
    reparser = FakeReparser(profile=make_cv_profile())
    workflow = Workflow(profile=incomplete, reparser=reparser)

    state = await workflow.run()

    feedback = one(state, sender=A.REVIEWER, receiver=A.CV, kind=K.FEEDBACK)
    assert feedback.data["issues"][0]["code"] == "cv_missing_sections"
    assert reparser.calls == [feedback.content]
    reread = find(state, sender=A.CV, kind=K.RESULT)[-1]
    assert reread.data["improved"] is True
    assert reread.data["decisions"][0]["action"] == "RereadCV"
    # The better profile is saved and every later step ran on it again.
    assert workflow.cv_repository.profiles[CV_ID].educations
    assert len(find(state, sender=A.JOB_SEARCH, kind=K.RESULT)) == 2


async def test_rw_10_each_target_is_sent_back_at_most_max_revisions_times():
    workflow = Workflow(store=JobStore([thin_job(i) for i in range(3)]))

    state = await workflow.run()

    assert len(find(state, sender=A.REVIEWER, kind=K.FEEDBACK)) == 1
    assert state["reviews"][-1].approved  # accepted with notes, no endless loop
    final = state["final_recommendation"]
    # No retry left and still no usable job: the user is asked how to widen it.
    assert "mở rộng tiêu chí" in final.follow_up_question
    assert final.answer.endswith(final.follow_up_question)


# --------------------------------------------------------------------------
# Weak results and limits: the user is asked, not left with a bare answer
# --------------------------------------------------------------------------
async def test_rw_10b_weak_matches_end_with_a_question_from_the_reviewer():
    jobs = [rich_job(i) for i in range(3)]
    workflow = Workflow(store=JobStore(jobs))
    for job in jobs:
        workflow.matching.scores[job.job_id] = 40.0

    state = await workflow.run()

    question = one(state, sender=A.REVIEWER, receiver=A.USER, kind=K.QUERY)
    assert "phù hợp ở mức thấp (cao nhất 40/100" in question.content
    report = find(state, sender=A.REVIEWER, kind=K.RESULT)[-1]
    assert report.status == ReportStatus.NEEDS_INPUT
    assert report.data["user_question"] == question.content
    final = state["final_recommendation"]
    assert state["stop_reason"] == "completed" and final.limitations == []
    assert final.follow_up_question == question.content
    assert final.answer.endswith(question.content)
    # The weak jobs are still shown.
    assert len(final.recommended_jobs) == 3


async def test_rw_10c_a_run_that_hits_the_step_budget_says_so_and_asks():
    jobs = [rich_job(i) for i in range(3)]
    workflow = Workflow(store=JobStore(jobs), orchestrator_max_steps=6)
    for job in jobs:
        workflow.matching.scores[job.job_id] = 40.0

    state = await workflow.run("Gợi ý việc phù hợp với CV và lộ trình học để lên Senior")

    assert state["stop_reason"] == "step_budget"
    assert A.REVIEWER not in state["completed_steps"]  # stopped before the review
    final = state["final_recommendation"]
    assert "hết số bước xử lý" in final.limitations[0]
    assert "chưa được kiểm tra chất lượng" in final.limitations[0]
    # The Reviewer did not run, so its rules wrote the question.
    assert "phù hợp ở mức thấp" in final.follow_up_question
    assert final.limitations[0] in final.answer
    assert final.answer.endswith(final.follow_up_question)
    assert find(state, sender=A.ORCHESTRATOR, kind=K.FINAL)[0].data["stop_reason"] == (
        "step_budget"
    )


# --------------------------------------------------------------------------
# Other goals
# --------------------------------------------------------------------------
async def test_rw_11_cv_review_runs_only_the_cv_agent():
    workflow = Workflow()

    state = await workflow.run("Nhận xét CV của tôi")

    assert workers_that_ran(state) == [A.CV, A.REVIEWER]
    assert len(workflow.cv_analysis.inputs) == 1
    assert state["final_recommendation"].cv_review.overall_score == 76


async def test_rw_12_career_plan_without_cv_uses_the_market_only():
    workflow = Workflow()

    state = await workflow.run("Lộ trình để trở thành Data Engineer", cv_id=None)

    assert workers_that_ran(state) == [A.JOB_SEARCH, A.CAREER_ADVISOR, A.REVIEWER]
    advice = workflow.career_advice.inputs[0]
    assert advice.cv_profile is None
    assert any("Kỹ năng được yêu cầu" in note for note in advice.agent_notes)
    assert state["final_recommendation"].career_plan is not None


# --------------------------------------------------------------------------
# Run service (what the API uses)
# --------------------------------------------------------------------------
async def test_rw_13_run_service_executes_in_background_and_persists():
    workflow = Workflow()
    repository = MemoryRunRepository()
    service = RecommendationRunService(graph=workflow.graph, repository=repository)
    user, other = uuid4(), uuid4()

    started = await service.start(user_id=user, message=RECOMMEND, cv_id=CV_ID)
    assert started.status == RecommendationRunStatus.QUEUED
    with pytest.raises(Exception) as busy:
        await service.start(user_id=user, message="Thêm nữa", cv_id=CV_ID)
    assert getattr(busy.value, "status_code", None) == 409

    run = await wait_for(service, user, started.run_id)

    assert run.status == RecommendationRunStatus.COMPLETED, run.error_message
    assert run.result is not None and len(run.result.recommended_jobs) == 3
    assert run.current_agent is None
    status = {step.agent: step.status for step in run.steps}
    for agent in run.plan:
        assert status[agent] == AgentStepStatus.DONE, agent
    assert status[A.ORCHESTRATOR] == AgentStepStatus.DONE
    assert status[A.COVER_LETTER_WRITER] == AgentStepStatus.SKIPPED
    assert repository.runs[run.run_id][1].status == RecommendationRunStatus.COMPLETED

    threads = await service.list_conversations(user_id=user)
    assert [t.thread_id for t in threads] == [run.thread_id]
    assert await service.list_conversations(user_id=other) == []
    with pytest.raises(Exception) as hidden:
        await service.get(user_id=other, run_id=run.run_id)
    assert getattr(hidden.value, "status_code", None) == 404

    assert await service.delete_for_cv(user_id=user, cv_id=CV_ID) == [run.thread_id]
    assert repository.runs == {}


async def test_rw_14_a_follow_up_message_uses_the_conversation_context():
    workflow = Workflow()
    service = RecommendationRunService(graph=workflow.graph, repository=MemoryRunRepository())
    user = uuid4()

    first = await service.start(user_id=user, message=RECOMMEND, cv_id=CV_ID)
    first = await wait_for(service, user, first.run_id)
    shown = first.result.job_postings

    # No CV attached this time: the conversation's CV and jobs are used.
    second = await service.start(
        user_id=user, message="Viết thư ứng tuyển cho việc J2", thread_id=first.thread_id
    )
    assert second.cv_id == CV_ID and second.thread_id == first.thread_id
    second = await wait_for(service, user, second.run_id)

    assert second.status == RecommendationRunStatus.COMPLETED, second.error_message
    assert second.goals == [UserGoal.COVER_LETTER]
    assert [i.job.job_id for i in workflow.cover_letter.inputs] == [shown[1].job_id]
    assert second.result.cover_letter_job.job_id == shown[1].job_id

    thread = await service.get_conversation(user_id=user, thread_id=first.thread_id)
    assert [run.run_id for run in thread.runs] == [first.run_id, second.run_id]

    await service.delete_conversation(user_id=user, thread_id=first.thread_id)
    assert await service.list_conversations(user_id=user) == []
    with pytest.raises(Exception) as missing:
        await service.start(user_id=user, message="Hi", thread_id=first.thread_id)
    assert getattr(missing.value, "status_code", None) == 404


async def test_rw_15_a_critique_in_the_same_conversation_reaches_the_owner_agent():
    jobs = [rich_job(i) for i in range(3)]
    workflow = Workflow(store=JobStore(jobs))
    workflow.matching.missing[jobs[1].job_id] = ["Docker"]
    workflow.matching.scores[jobs[1].job_id] = 60
    workflow.matching.rescored[jobs[1].job_id] = 82
    service = RecommendationRunService(graph=workflow.graph, repository=MemoryRunRepository())
    user = uuid4()

    first = await service.start(user_id=user, message=RECOMMEND, cv_id=CV_ID)
    first = await wait_for(service, user, first.run_id)
    second = await service.start(
        user_id=user,
        message="Sao lại chấm tôi thiếu Docker? Tôi có Docker mà",
        thread_id=first.thread_id,
    )
    second = await wait_for(service, user, second.run_id)

    assert second.status == RecommendationRunStatus.COMPLETED, second.error_message
    assert second.goals == [UserGoal.CRITIQUE]
    assert second.result.critique_responses[0].agent == A.MATCHING
    assert second.result.critique_responses[0].verdict.value == "accepted"


async def test_rw_16_a_stored_running_run_without_a_process_is_reported_interrupted():
    repository = MemoryRunRepository()
    user = uuid4()
    orphan = RecommendationRunData(
        run_id=uuid4(), cv_id=CV_ID, status=RecommendationRunStatus.RUNNING
    )
    await repository.save(user_id=user, run=orphan)
    service = RecommendationRunService(graph=Workflow().graph, repository=repository)

    run = await service.get(user_id=user, run_id=orphan.run_id)

    assert run.status == RecommendationRunStatus.FAILED
    assert run.error_code == "RUN_INTERRUPTED"


async def test_rw_17_the_user_approves_a_cover_letter_once_and_only_their_own():
    workflow = Workflow()
    repository = MemoryRunRepository()
    service = RecommendationRunService(graph=workflow.graph, repository=repository)
    user, other = uuid4(), uuid4()

    first = await wait_for(
        service, user, (await service.start(user_id=user, message=RECOMMEND, cv_id=CV_ID)).run_id
    )
    # An answer without a letter has nothing to approve.
    with pytest.raises(Exception) as nothing:
        await service.approve_cover_letter(user_id=user, run_id=first.run_id)
    assert getattr(nothing.value, "status_code", None) == 409

    second = await service.start(
        user_id=user, message="Viết thư ứng tuyển cho việc J2", thread_id=first.thread_id
    )
    second = await wait_for(service, user, second.run_id)
    assert second.result.cover_letter is not None
    assert second.cover_letter_approved_at is None

    with pytest.raises(Exception) as hidden:
        await service.approve_cover_letter(user_id=other, run_id=second.run_id)
    assert getattr(hidden.value, "status_code", None) == 404

    approved = await service.approve_cover_letter(user_id=user, run_id=second.run_id)
    assert approved.cover_letter_approved_at is not None
    assert repository.runs[second.run_id][1].cover_letter_approved_at == (
        approved.cover_letter_approved_at
    )
    again = await service.approve_cover_letter(user_id=user, run_id=second.run_id)
    assert again.cover_letter_approved_at == approved.cover_letter_approved_at
    stored = await service.get(user_id=user, run_id=second.run_id)
    assert stored.cover_letter_approved_at == approved.cover_letter_approved_at


async def test_rw_18_the_orchestrator_keeps_an_approved_letter_unless_asked_for_a_new_one():
    workflow = Workflow()
    service = RecommendationRunService(graph=workflow.graph, repository=MemoryRunRepository())
    user = uuid4()

    async def say(message: str, thread_id=None, cv_id=None) -> RecommendationRunData:
        started = await service.start(
            user_id=user, message=message, thread_id=thread_id, cv_id=cv_id
        )
        return await wait_for(service, user, started.run_id)

    first = await say(RECOMMEND, cv_id=CV_ID)
    thread = first.thread_id
    letter = await say("Viết thư ứng tuyển cho việc J2", thread)
    await service.approve_cover_letter(user_id=user, run_id=letter.run_id)
    written = len(workflow.cover_letter.inputs)

    # The same request again: the approved letter is kept and the user asked.
    again = await say("Viết thư ứng tuyển cho việc J2", thread)
    assert again.status == RecommendationRunStatus.COMPLETED, again.error_message
    assert len(workflow.cover_letter.inputs) == written
    assert A.COVER_LETTER_WRITER not in again.plan
    assert again.result.cover_letter is None
    assert again.result.missing_inputs == [MissingInput.LETTER_REWRITE]
    assert again.result.headline == "Bạn đã duyệt thư ứng tuyển cho việc này rồi."
    assert "viết lại thư" in again.result.answer
    assert "chưa viết được" not in again.result.answer
    plan_note = next(
        m for m in again.messages
        if m.sender == A.ORCHESTRATOR and m.receiver == A.USER and m.kind == K.INFORM
    )
    assert plan_note.data["approved_letter_job"] == letter.result.cover_letter_job.title

    # Asked for explicitly: a new letter, and the approved one is mentioned.
    rewrite = await say("Viết lại thư cho việc J2, nhấn mạnh kinh nghiệm Python", thread)
    assert rewrite.status == RecommendationRunStatus.COMPLETED, rewrite.error_message
    assert len(workflow.cover_letter.inputs) == written + 1
    assert rewrite.result.cover_letter is not None
    assert rewrite.cover_letter_approved_at is None
    assert any("đã duyệt" in note for note in rewrite.result.limitations)
    assert rewrite.result.limitations[-1] in rewrite.result.answer


def test_rw_18b_rules_read_an_explicit_rewrite_of_an_approved_letter():
    from datetime import datetime, timezone

    from app.agents.orchestrator_agent import RequestContext, rule_analysis
    from app.schemas.recommendation import ApprovedLetter, JobPosting

    approved = ApprovedLetter(
        run_id=uuid4(),
        job=JobPosting.from_normalized(rich_job(1)),
        subject="Ứng tuyển",
        approved_at=datetime.now(timezone.utc),
    )

    def flag(message: str, letters=(approved,)) -> bool:
        context = RequestContext(message=message, has_cv=True, approved_letters=letters)
        return rule_analysis(context).rewrite_approved_letter

    assert flag("Viết lại thư cho việc J2")
    assert flag("Cho mình bản mới của thư")
    assert not flag("Viết thư ứng tuyển cho việc J2")
    assert not flag("Viết lại thư cho việc J2", letters=())
    # "viết lại thư" is still a cover letter request.
    context = RequestContext(message="Viết lại thư cho việc J2", has_cv=True)
    assert rule_analysis(context).goals == [UserGoal.COVER_LETTER]

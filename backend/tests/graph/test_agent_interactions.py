"""Use cases where agents exchange messages, and the user disputes a result.

UC1  Matching Agent <-> CV Agent: a requirement scored as missing is checked
     against the CV; found evidence makes the job be scored again.
UC2  Matching Agent -> Job Search Agent, through the Orchestrator: the jobs
     found fit poorly, search again. The Orchestrator honours or declines.
UC3  Career Advisor <-> Job Search Agent: how many open jobs ask for each
     skill; the plan's priorities follow the demand.
UC3b Career Advisor with its market tools: asked where a role leads ("5 năm
     nữa"), its LLM picks the trend, level and salary tools; the plan and the
     reply quote only their numbers, with their caveats.
UC4  Cover Letter Writer <-> CV Agent: a claim in the letter is checked; the
     letter is rewritten without what the CV does not support.
UC5  The user disputes a result (critique): the agent that produced it checks
     the claim against the evidence and accepts, partially accepts or
     rejects it, with the reason, instead of simply agreeing.
UC6  Reviewer -> agent feedback loops: see ``test_recommendation_workflow``.
UC6b Reviewer <-> CV Agent: during its review the Reviewer's LLM checks a
     doubtful gap with the CV Agent before it decides; weak results it
     cannot fix end with a question to the user (``test_recommendation_
     workflow`` rw_10b/rw_10c).
UC7  The Orchestrator's LLM decides at choice points (honour or decline a
     request, retry a failed agent); invalid choices fall back to the rules.

Every exchange is a message in the shared log (query/answer, feedback,
critique/answer, inform), which is what these tests read.
"""

from __future__ import annotations

from app.schemas.agent_protocol import MessageKind, ReportStatus
from app.schemas.recommendation import CritiqueVerdict, PipelineAgent, UserGoal
from tests.conftest import ai_tool_calls, make_cv_profile, tool_call
from app.tools.market_insights import MarketInsights
from tests.workflow_kit import (
    CV_ID,
    PASTED_JD,
    FailingOnceCareerAdvice,
    FakeMarketStats,
    FlaggedLetters,
    JobStore,
    ScoredCVAnalysis,
    ToolLLM,
    Workflow,
    contains_in_order,
    find,
    flow,
    growing_role_market,
    one,
    rich_job,
)

A = PipelineAgent
K = MessageKind


def scored(workflow: Workflow, jobs, scores, *, missing=None, rescored=None):
    for job, score in zip(jobs, scores, strict=True):
        workflow.matching.scores[job.job_id] = score
    for index, requirements in (missing or {}).items():
        workflow.matching.missing[jobs[index].job_id] = requirements
    for index, score in (rescored or {}).items():
        workflow.matching.rescored[jobs[index].job_id] = score


# --------------------------------------------------------------------------
# UC1: Matching Agent <-> CV Agent
# --------------------------------------------------------------------------
async def test_uc1_matching_asks_the_cv_agent_and_rescores_with_the_evidence():
    jobs = [rich_job(i) for i in range(3)]
    workflow = Workflow(store=JobStore(jobs))
    scored(workflow, jobs, (70, 65, 62), missing={0: ["Docker"]}, rescored={0: 85})

    state = await workflow.run()

    assert contains_in_order(
        flow(state),
        [
            ("orchestrator_agent", "matching_agent", "task"),
            ("matching_agent", "cv_agent", "query"),
            ("cv_agent", "matching_agent", "answer"),
            ("matching_agent", "orchestrator_agent", "result"),
        ],
    )
    query = one(state, sender=A.MATCHING, receiver=A.CV, kind=K.QUERY)
    answer = one(state, sender=A.CV, receiver=A.MATCHING, kind=K.ANSWER)
    assert query.data["terms"] == ["Docker"]
    assert answer.reply_to == query.seq
    assert answer.data["found"] is True and answer.data["evidence"]
    # The CV Agent searched the CV (its own tool) before answering.
    assert [step["action"] for step in answer.data["decisions"]] == [
        "SearchCV",
        "AnswerQuestion",
    ]
    report = one(state, sender=A.MATCHING, kind=K.RESULT)
    assert report.data["verifications"] == [
        {"requirement": "Docker", "found": True, "score_before": 70.0, "score_after": 85.0}
    ]
    assert [step["action"] for step in report.data["decisions"]] == [
        "AskCVAgent",
        "FinishMatching",
    ]
    # The job was scored again with the CV Agent's evidence.
    assert any("Docker" in note for _, note in workflow.matching.feedback)
    top = state["final_recommendation"].recommended_jobs[0]
    assert (top.job_id, top.overall_score, top.previous_score) == (jobs[0].job_id, 85, 70)
    assert top.verified_evidence


async def test_uc1b_no_evidence_in_the_cv_leaves_the_score_unchanged():
    jobs = [rich_job(i) for i in range(3)]
    workflow = Workflow(store=JobStore(jobs))
    scored(workflow, jobs, (70, 65, 62), missing={0: ["Kubernetes"]}, rescored={0: 90})

    state = await workflow.run()

    answer = one(state, sender=A.CV, receiver=A.MATCHING, kind=K.ANSWER)
    assert answer.data["found"] is False
    assert answer.status == ReportStatus.NO_RESULTS
    assert workflow.matching.feedback == []  # nothing to rescore with
    assert state["final_recommendation"].recommended_jobs[0].overall_score == 70


async def test_uc1c_the_cv_agent_adds_a_skill_the_cv_text_proves():
    from app.schemas.cv_profile import WorkExperience

    profile = make_cv_profile(
        skills=["Python", "FastAPI"],
        work_experiences=[
            WorkExperience(
                job_title="Backend Developer",
                company="Example Co",
                location="Ho Chi Minh",
                start_date="01/2022",
                end_date="01/2024",
                is_current=False,
                responsibilities=["Deployed the services with Docker Compose"],
                achievements=[],
            )
        ],
    )
    jobs = [rich_job(i) for i in range(3)]
    workflow = Workflow(store=JobStore(jobs), profile=profile)
    scored(workflow, jobs, (70, 65, 62), missing={0: ["Docker"]}, rescored={0: 80})

    state = await workflow.run()

    answer = one(state, sender=A.CV, receiver=A.MATCHING, kind=K.ANSWER)
    assert answer.data["added_skill"] == "Docker"
    assert "Docker" in workflow.cv_repository.profiles[CV_ID].skills
    assert "Docker" in state["cv_profile"].skills


# --------------------------------------------------------------------------
# UC2: Matching Agent -> Job Search Agent through the Orchestrator
# --------------------------------------------------------------------------
def poor_then_good():
    poor = [rich_job(i) for i in range(3)]
    good = [rich_job(i, title="Backend Engineer") for i in range(10, 13)]
    return poor, good


async def test_uc2_the_orchestrator_passes_on_a_request_for_a_new_search():
    poor, good = poor_then_good()
    workflow = Workflow(store=JobStore(poor, good))
    scored(workflow, poor + good, (40, 42, 38, 80, 78, 75))

    state = await workflow.run()

    request = one(state, sender=A.MATCHING, receiver=A.JOB_SEARCH, kind=K.FEEDBACK)
    assert "phù hợp thấp" in request.content
    assert request.data["search_query"] == "Backend Developer"
    task = find(state, sender=A.ORCHESTRATOR, receiver=A.JOB_SEARCH, kind=K.TASK)[-1]
    assert task.data["feedback_seq"] == request.seq
    assert task.data["requested_by"] == "matching_agent"
    second = find(state, sender=A.JOB_SEARCH, kind=K.RESULT)[-1]
    assert second.data["requested_by"] == "matching_agent"
    assert [r.query for r in workflow.store.requests] == [
        "Backend Developer Python Airflow",
        "Backend Developer",
    ]
    # A pair of agents gets one request per message: no second request.
    assert state["request_counts"] == {"matching_agent>job_search_agent": 1}
    assert len(find(state, sender=A.MATCHING, kind=K.FEEDBACK)) == 1
    titles = [job.title for job in state["final_recommendation"].recommended_jobs]
    assert titles[0].startswith("Backend Engineer")


async def test_uc2b_the_orchestrator_llm_declines_the_request_and_says_why():
    poor, good = poor_then_good()
    llm = ToolLLM(
        [
            ai_tool_calls(
                tool_call(
                    "HandoffToAgent",
                    agent="reviewer_agent",
                    reason="Người dùng chỉ cần đánh giá các việc hiện có.",
                )
            )
        ]
    )
    workflow = Workflow(store=JobStore(poor, good), orchestrator_llm=llm)
    scored(workflow, poor + good, (40, 42, 38, 80, 78, 75))

    state = await workflow.run()

    request = one(state, sender=A.MATCHING, receiver=A.JOB_SEARCH, kind=K.FEEDBACK)
    declined = one(state, sender=A.ORCHESTRATOR, receiver=A.MATCHING, kind=K.INFORM)
    assert declined.reply_to == request.seq and declined.data["declined"] is True
    assert declined.data["source"] == "llm"
    assert "chỉ cần đánh giá" in declined.content
    # The LLM saw both options and only one search ran.
    assert len(llm.calls) == 1
    assert {tool.__name__ for tool in llm.bound_tools} == {"HandoffToAgent"}
    assert len(workflow.store.requests) == 1
    reviewer_task = one(state, sender=A.ORCHESTRATOR, receiver=A.REVIEWER, kind=K.TASK)
    assert reviewer_task.data["options"] == ["request:job_search_agent", "step:reviewer_agent"]


async def test_uc2c_no_request_when_the_jobs_already_fit():
    state = await Workflow().run()  # every job scores 72

    assert find(state, sender=A.MATCHING, kind=K.FEEDBACK) == []


# --------------------------------------------------------------------------
# UC3: Career Advisor <-> Job Search Agent (market demand)
# --------------------------------------------------------------------------
async def test_uc3_career_advisor_ranks_skills_by_the_demand_job_search_reports():
    market = [rich_job(i, skills=["Python", "Kubernetes", "AWS"]) for i in range(3)]
    store = JobStore(market, demand={"Kubernetes": 12, "AWS": 3})
    workflow = Workflow(store=store)

    state = await workflow.run("Tôi nên học gì để phát triển sự nghiệp backend?")

    assert state["plan"] == [A.CV, A.JOB_SEARCH, A.MATCHING, A.CAREER_ADVISOR, A.REVIEWER]
    assert contains_in_order(
        flow(state),
        [
            ("orchestrator_agent", "career_advisor_agent", "task"),
            ("career_advisor_agent", "job_search_agent", "query"),
            ("job_search_agent", "career_advisor_agent", "answer"),
            ("career_advisor_agent", "orchestrator_agent", "result"),
        ],
    )
    query = one(state, sender=A.CAREER_ADVISOR, receiver=A.JOB_SEARCH, kind=K.QUERY)
    assert query.data["skills"][:2] == ["Kubernetes", "AWS"]
    assert [r.filters.skills for r in store.demand_requests][:2] == [["Kubernetes"], ["AWS"]]
    answer = one(state, sender=A.JOB_SEARCH, receiver=A.CAREER_ADVISOR, kind=K.ANSWER)
    assert answer.reply_to == query.seq and "Kubernetes: 12" in answer.content
    report = one(state, sender=A.CAREER_ADVISOR, kind=K.RESULT)
    assert "Ưu tiên: Kubernetes, AWS" in report.content
    # The demand reaches the plan writer (tool) and the user.
    notes = " ".join(workflow.career_advice.inputs[0].agent_notes)
    assert "Kubernetes: 12" in notes
    demand = {item.skill: item.jobs for item in state["final_recommendation"].market_demand}
    assert demand["Kubernetes"] == 12 and demand["AWS"] == 3


# --------------------------------------------------------------------------
# UC3b: Career Advisor's market tools (where a role leads)
# --------------------------------------------------------------------------
async def test_uc3b_career_advisor_llm_reads_the_market_before_answering_the_future():
    market = [rich_job(i, skills=["Python", "Spark", "Airflow"]) for i in range(3)]
    stats = FakeMarketStats({"data engineer": growing_role_market()})
    career_llm = ToolLLM(
        [
            ai_tool_calls(tool_call("CheckDemandTrend", role="data engineer", reason="tương lai")),
            ai_tool_calls(tool_call("CheckRoleLadder", role="data engineer", reason="thăng tiến")),
            ai_tool_calls(
                tool_call(
                    "WritePlan",
                    priority_skills=["Spark", "Airflow"],
                    reason="Tin senior đòi hỏi Spark, Airflow; tỷ lệ tin tăng 1,0% → 1,6%.",
                )
            ),
        ]
    )
    workflow = Workflow(
        store=JobStore(market),
        career_llm=career_llm,
        market=MarketInsights(stats),
    )

    state = await workflow.run("Nếu tôi theo data engineer thì 5 năm nữa sẽ như thế nào?")

    assert A.CAREER_ADVISOR in state["plan"]
    report = one(state, sender=A.CAREER_ADVISOR, kind=K.RESULT)
    assert "Số liệu thị trường: data engineer (113 tin)" in report.content
    assert [d["action"] for d in report.data["decisions"]] == [
        "CheckDemandTrend",
        "CheckRoleLadder",
        "WritePlan",
    ]
    assert {d["source"] for d in report.data["decisions"]} == {"llm"}
    assert [kind for kind, _ in stats.calls] == ["trend", "levels"]  # no salary asked
    # The numbers reach the plan writer (tool) with the rule to cite only them.
    notes = " ".join(workflow.career_advice.inputs[0].agent_notes)
    assert "tỷ lệ tin 2026-08 1,0% → 2026-12 1,6%" in notes
    assert "nhận định, không phải số liệu" in notes
    # ...and the user, with the caveats.
    final = state["final_recommendation"]
    [outlook] = final.market_outlook
    assert outlook.trend_direction == "up" and outlook.checked == ["trend", "levels"]
    assert "Số liệu từ kho tin tuyển dụng" in final.answer
    assert "không đủ để dự báo" in final.answer


async def test_uc3b_without_an_llm_the_rules_read_the_market_for_the_cv_role():
    market = [rich_job(i, skills=["Python", "Kubernetes"]) for i in range(3)]
    stats = FakeMarketStats({"backend developer": growing_role_market()})
    workflow = Workflow(store=JobStore(market), market=MarketInsights(stats))

    state = await workflow.run("Nếu tôi theo ngành này thì 5 năm nữa sẽ như thế nào?")

    assert state["plan"] == [A.CV, A.JOB_SEARCH, A.MATCHING, A.CAREER_ADVISOR, A.REVIEWER]
    [outlook] = state["final_recommendation"].market_outlook
    assert outlook.role == "Backend Developer"  # the role the CV fits
    assert outlook.checked == ["trend", "levels"]
    report = one(state, sender=A.CAREER_ADVISOR, kind=K.RESULT)
    assert {d["source"] for d in report.data["decisions"]} == {"policy"}


# --------------------------------------------------------------------------
# UC4: Cover Letter Writer <-> CV Agent
# --------------------------------------------------------------------------
async def test_uc4_the_writer_rewrites_a_letter_that_cites_unsupported_claims():
    letters = FlaggedLetters()
    workflow = Workflow(cover_letter=letters)

    state = await workflow.run("Viết thư ứng tuyển cho công việc này:\n" + PASTED_JD)

    assert state["plan"] == [A.CV, A.COVER_LETTER_WRITER, A.REVIEWER]
    report = one(state, sender=A.COVER_LETTER_WRITER, kind=K.RESULT)
    assert report.data["revisions"] == 1
    assert [step["action"] for step in report.data["decisions"]] == [
        "ReviseLetter",
        "FinishLetter",
    ]
    assert "5 năm Kubernetes" in letters.inputs[1].user_request  # told what to drop
    assert state["final_recommendation"].cover_letter.grounding_warnings == []


async def test_uc4b_with_an_llm_the_writer_asks_the_cv_agent_before_rewriting():
    llm = ToolLLM(
        [
            ai_tool_calls(
                tool_call("AskCVAgent", claim="5 năm Kubernetes", terms=["Kubernetes"])
            ),
            ai_tool_calls(
                tool_call(
                    "ReviseLetter",
                    call_id="call-2",
                    instructions="Bỏ câu về Kubernetes vì CV Agent không tìm thấy.",
                )
            ),
            ai_tool_calls(tool_call("FinishLetter", call_id="call-3", reason="Đã sửa.")),
        ]
    )
    workflow = Workflow(cover_letter=FlaggedLetters(), letter_llm=llm)

    state = await workflow.run("Viết thư ứng tuyển cho công việc này:\n" + PASTED_JD)

    assert contains_in_order(
        flow(state),
        [
            ("orchestrator_agent", "cover_letter_agent", "task"),
            ("cover_letter_agent", "cv_agent", "query"),
            ("cv_agent", "cover_letter_agent", "answer"),
            ("cover_letter_agent", "orchestrator_agent", "result"),
        ],
    )
    assert one(state, sender=A.CV, receiver=A.COVER_LETTER_WRITER).data["found"] is False
    report = one(state, sender=A.COVER_LETTER_WRITER, kind=K.RESULT)
    assert report.data["claims_checked"] == [{"claim": "5 năm Kubernetes", "found": False}]
    assert {step["source"] for step in report.data["decisions"]} == {"llm"}
    # The CV Agent's answer came back to the LLM as the tool result.
    tool_results = [m for m in llm.calls[1] if m.type == "tool"]
    assert "không tìm thấy" in tool_results[0].content


# --------------------------------------------------------------------------
# UC5: the user disputes a result
# --------------------------------------------------------------------------
async def recommended(workflow_kwargs=None, *, missing=None, rescored=None):
    jobs = [rich_job(i) for i in range(3)]
    workflow = Workflow(store=JobStore(jobs), **(workflow_kwargs or {}))
    # J1 fits (nothing to verify); the second job misses a requirement.
    scored(workflow, jobs, (85, 60, 62), missing=missing, rescored=rescored)
    first = await workflow.run()
    return workflow, jobs, first


async def test_uc5a_job_fit_critique_accepted_after_the_cv_agent_finds_evidence():
    workflow, jobs, first = await recommended(missing={1: ["Docker"]}, rescored={1: 82})

    state = await workflow.run("Sao lại đánh giá tôi thiếu Docker? Tôi có Docker mà", after=first)

    analysis = state["analysis"]
    assert analysis.goals == [UserGoal.CRITIQUE]
    assert analysis.critique_aspect.value == "job_fit"
    assert analysis.claimed_skills == ["Docker"]
    assert state["plan"] == [A.CV, A.MATCHING, A.REVIEWER]
    critique = one(state, sender=A.USER, receiver=A.MATCHING, kind=K.CRITIQUE)
    assert contains_in_order(
        flow(state),
        [
            ("user", "matching_agent", "critique"),
            ("matching_agent", "cv_agent", "query"),
            ("cv_agent", "matching_agent", "answer"),
            ("matching_agent", "user", "answer"),
        ],
    )
    reply = one(state, sender=A.MATCHING, receiver=A.USER, kind=K.ANSWER)
    assert reply.reply_to == critique.seq
    assert reply.data["verdict"] == "accepted"
    assert "60 → 82" in reply.content
    result = state["final_recommendation"]
    assert result.critique_responses[0].verdict == CritiqueVerdict.ACCEPTED
    assert result.answer.startswith("**Matching Agent** (đồng ý)")
    disputed = next(job for job in result.recommended_jobs if job.job_id == jobs[1].job_id)
    assert (disputed.previous_score, disputed.overall_score) == (60, 82)


async def test_uc5b_job_fit_critique_rejected_when_the_cv_has_no_evidence():
    workflow, jobs, first = await recommended(missing={1: ["Kubernetes"]}, rescored={1: 90})

    state = await workflow.run("Tôi có Kubernetes mà, sao lại chấm thiếu?", after=first)

    reply = one(state, sender=A.MATCHING, receiver=A.USER, kind=K.ANSWER)
    assert reply.data["verdict"] == "rejected"
    assert "không thấy bằng chứng" in reply.content
    disputed = next(
        job
        for job in state["final_recommendation"].recommended_jobs
        if job.job_id == jobs[1].job_id
    )
    assert disputed.overall_score == 60  # the claim did not change the score


async def test_uc5c_job_preference_critique_searches_again_without_the_disputed_jobs():
    backend = [rich_job(i) for i in range(3)]
    data_jobs = [rich_job(i, title="Data Engineer") for i in range(20, 23)]
    workflow = Workflow(store=JobStore(backend, backend, data_jobs))
    first = await workflow.run()

    state = await workflow.run("Tôi không muốn làm backend, chỉ muốn làm data", after=first)

    assert state["analysis"].critique_aspect.value == "job_preference"
    one(state, sender=A.USER, receiver=A.JOB_SEARCH, kind=K.CRITIQUE)
    # Nothing new in the first search: partly accepted; the Reviewer's retry
    # (still with the user's words, not the CV's roles) finds data jobs.
    answers = find(state, sender=A.JOB_SEARCH, receiver=A.USER, kind=K.ANSWER)
    assert [a.data["verdict"] for a in answers] == ["partial", "accepted"]
    assert [r.query for r in workflow.store.requests][1:] == [
        "Tôi không muốn làm backend, chỉ muốn làm data"
    ] * 2
    titles = [job.title for job in state["final_recommendation"].recommended_jobs]
    assert titles and all(title.startswith("Data Engineer") for title in titles)
    assert state["final_recommendation"].critique_responses[0].verdict == (
        CritiqueVerdict.ACCEPTED
    )


async def test_uc5d_cv_review_critique_rejected_with_the_reason():
    workflow = Workflow()
    first = await workflow.run("Nhận xét CV của tôi")

    state = await workflow.run(
        "Đánh giá CV chưa công bằng, tôi có kinh nghiệm Docker mà", after=first
    )

    assert state["plan"] == [A.CV, A.REVIEWER]
    reply = one(state, sender=A.CV, receiver=A.USER, kind=K.ANSWER)
    assert reply.data["verdict"] == "rejected"
    assert "76/100" in reply.content and "CV có ghi Docker" in reply.content
    assert "Người dùng phản biện" in workflow.cv_analysis.inputs[1].user_request


async def test_uc5e_cv_review_critique_accepted_when_the_new_review_scores_higher():
    workflow = Workflow(cv_analysis=ScoredCVAnalysis(70, 78))
    first = await workflow.run("Nhận xét CV của tôi")

    state = await workflow.run("Nhận xét CV chưa đúng, CV của tôi có dự án mà", after=first)

    reply = one(state, sender=A.CV, receiver=A.USER, kind=K.ANSWER)
    assert reply.data["verdict"] == "accepted"
    assert "70 lên 78" in reply.content


async def test_uc5f_career_plan_critique_checked_against_market_demand():
    workflow = Workflow(store=JobStore(demand={"AWS": 15, "Flutter": 1}))
    first = await workflow.run("Lộ trình nghề nghiệp backend cho tôi")

    accepted = await workflow.run("Lộ trình không hợp lý, tôi muốn tập trung vào AWS", after=first)
    partial = await workflow.run("Lộ trình không hợp lý, tôi muốn học Flutter", after=first)

    for state in (accepted, partial):
        assert contains_in_order(
            flow(state),
            [
                ("user", "career_advisor_agent", "critique"),
                ("career_advisor_agent", "job_search_agent", "query"),
                ("job_search_agent", "career_advisor_agent", "answer"),
                ("career_advisor_agent", "user", "answer"),
            ],
        )
    yes = one(accepted, sender=A.CAREER_ADVISOR, receiver=A.USER, kind=K.ANSWER)
    assert yes.data["verdict"] == "accepted" and "AWS (15 tin)" in yes.content
    some = one(partial, sender=A.CAREER_ADVISOR, receiver=A.USER, kind=K.ANSWER)
    assert some.data["verdict"] == "partial" and "1 tin yêu cầu Flutter" in some.content


async def test_uc5g_cover_letter_critique_refuses_a_skill_the_cv_does_not_show():
    workflow = Workflow()
    first = await workflow.run("Viết thư ứng tuyển cho công việc này:\n" + PASTED_JD)

    refused = await workflow.run("Thư chưa đúng, thêm kinh nghiệm Kubernetes vào thư", after=first)
    added = await workflow.run("Thư chưa đúng, thêm kinh nghiệm Docker vào thư", after=first)

    no = one(refused, sender=A.COVER_LETTER_WRITER, receiver=A.USER, kind=K.ANSWER)
    assert no.data["verdict"] == "rejected"
    assert "không thêm Kubernetes" in no.content
    yes = one(added, sender=A.COVER_LETTER_WRITER, receiver=A.USER, kind=K.ANSWER)
    assert yes.data["verdict"] == "accepted" and yes.data["evidence"]
    # The letter is for the job of the earlier letter.
    assert refused["cover_letter_job"].job_id == first["cover_letter_job"].job_id


async def test_uc5h_a_place_name_is_not_mistaken_for_a_critique():
    workflow, _, first = await recommended()

    state = await workflow.run("Tìm thêm việc ở Sài Gòn", after=first)

    assert UserGoal.CRITIQUE not in state["analysis"].goals
    assert find(state, kind=K.CRITIQUE) == []


# --------------------------------------------------------------------------
# UC6b: Reviewer <-> CV Agent during the review
# --------------------------------------------------------------------------
async def test_uc6b_the_reviewer_checks_a_gap_with_the_cv_agent_before_deciding():
    jobs = [rich_job(i) for i in range(3)]
    workflow = Workflow(
        store=JobStore(jobs),
        reviewer_llm=ToolLLM(
            [
                ai_tool_calls(
                    tool_call(
                        "AskCVAgent",
                        question="CV có kinh nghiệm Terraform không?",
                        terms=["Terraform"],
                    )
                ),
                ai_tool_calls(
                    tool_call(
                        "ApproveRecommendation",
                        call_id="call-2",
                        reason="CV không có Terraform: điểm thấp ở J3 là đúng.",
                    )
                ),
            ]
        ),
    )
    scored(workflow, jobs, (78, 74, 62), missing={2: ["Terraform"]})

    state = await workflow.run()

    assert contains_in_order(
        flow(state),
        [
            ("orchestrator_agent", "reviewer_agent", "task"),
            ("reviewer_agent", "cv_agent", "query"),
            ("cv_agent", "reviewer_agent", "answer"),
            ("reviewer_agent", "orchestrator_agent", "result"),
        ],
    )
    query = one(state, sender=A.REVIEWER, receiver=A.CV, kind=K.QUERY)
    answer = one(state, sender=A.CV, receiver=A.REVIEWER, kind=K.ANSWER)
    assert query.data["terms"] == ["Terraform"] and answer.reply_to == query.seq
    report = find(state, sender=A.REVIEWER, kind=K.RESULT)[-1]
    assert [step["action"] for step in report.data["decisions"]] == [
        "AskCVAgent",
        "ApproveRecommendation",
    ]
    assert report.data["checks"][0].startswith("Hỏi CV Agent về Terraform")
    assert state["reviews"][-1].approved
    assert state["final_recommendation"].follow_up_question is None


# --------------------------------------------------------------------------
# UC7: the Orchestrator's LLM at choice points
# --------------------------------------------------------------------------
async def test_uc7_the_orchestrator_llm_retries_a_failed_agent():
    llm = ToolLLM(
        [
            ai_tool_calls(
                tool_call(
                    "HandoffToAgent",
                    agent="career_advisor_agent",
                    reason="Lỗi tạm thời, thử lại một lần.",
                )
            )
        ]
    )
    advice = FailingOnceCareerAdvice()
    workflow = Workflow(career_advice=advice, orchestrator_llm=llm)

    state = await workflow.run("Lộ trình để trở thành Data Engineer", cv_id=None)

    reports = find(state, sender=A.CAREER_ADVISOR, kind=K.RESULT)
    assert [r.status for r in reports] == [ReportStatus.FAILED, ReportStatus.OK]
    retry = find(state, sender=A.ORCHESTRATOR, receiver=A.CAREER_ADVISOR, kind=K.TASK)[-1]
    assert retry.data["source"] == "llm"
    assert "retry:career_advisor_agent" in retry.data["options"]
    assert state["retry_counts"] == {"career_advisor_agent": 1}
    assert state["final_recommendation"].career_plan is not None


async def test_uc7b_without_llm_the_rules_continue_the_plan_after_a_failure():
    workflow = Workflow(career_advice=FailingOnceCareerAdvice())

    state = await workflow.run("Lộ trình để trở thành Data Engineer", cv_id=None)

    assert len(find(state, sender=A.CAREER_ADVISOR, kind=K.RESULT)) == 1
    assert state["final_recommendation"].career_plan is None


async def test_uc7c_an_llm_choice_outside_the_options_falls_back_to_the_rules():
    poor, good = poor_then_good()
    llm = ToolLLM(
        [ai_tool_calls(tool_call("HandoffToAgent", agent="cv_agent", reason="Đọc lại CV."))]
    )
    workflow = Workflow(store=JobStore(poor, good), orchestrator_llm=llm)
    scored(workflow, poor + good, (40, 42, 38, 80, 78, 75))

    state = await workflow.run()

    task = find(state, sender=A.ORCHESTRATOR, receiver=A.JOB_SEARCH, kind=K.TASK)[-1]
    assert task.data["source"] == "fallback"  # rules: honour the request
    assert len(workflow.store.requests) == 2


async def test_uc7d_rules_mode_never_asks_the_llm():
    poor, good = poor_then_good()
    llm = ToolLLM([])
    workflow = Workflow(
        store=JobStore(poor, good), orchestrator_llm=llm, orchestrator_mode="rules"
    )
    scored(workflow, poor + good, (40, 42, 38, 80, 78, 75))

    await workflow.run()

    assert llm.calls == []

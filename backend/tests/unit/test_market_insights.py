"""The Career Advisor's market tools: levels, salary and the monthly trend of
a role, read from the job store.

The tools count; they never predict. These tests check the numbers, the
caveats that say how far the data reaches, and how the Career Advisor's LLM
(or its rules, without an LLM) decides which tools to run.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest

from app.agents.career_advisor_agent import (
    CareerAdvisorAgent,
    CareerContext,
    market_intent,
)
from app.schemas.agent_protocol import DecisionSource
from app.schemas.recommendation import MonthDemand
from app.tools.market_insights import (
    MarketInsights,
    outlook_note,
    role_label,
    role_terms,
    title_patterns,
    trend_direction,
)
from tests.conftest import (
    FakeCareerAdviceService,
    ScriptedToolLLM,
    ai_tool_calls,
    make_cv_profile,
    tool_call,
)
from tests.workflow_kit import FakeMarketStats, RoleMarket, growing_role_market

NOW = datetime(2026, 12, 15, tzinfo=UTC)


def insights(stats: FakeMarketStats) -> MarketInsights:
    return MarketInsights(stats, now=lambda: NOW)


def months(*rows: tuple[int, int]) -> list[MonthDemand]:
    return [
        MonthDemand(month=f"2026-{index + 1:02d}", jobs=jobs, total=total, share=jobs / total)
        for index, (jobs, total) in enumerate(rows)
    ]


# --------------------------------------------------------------------------
# Role -> title keywords
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("role", "terms"),
    [
        ("Senior Data Engineer", ["data engineer", "data developer"]),
        ("Kỹ sư dữ liệu", ["data engineer", "data developer"]),
        ("lập trình viên Java", ["java developer", "java engineer"]),
        ("Data Analyst", ["data analyst"]),
        ("Junior", []),
        ("", []),
    ],
)
def test_role_terms_drop_levels_and_translate_vietnamese_titles(role, terms):
    assert role_terms(role) == terms


def test_role_label_keeps_the_users_words_without_the_level():
    assert role_label("Senior Backend Developer") == "Backend Developer"
    assert role_label("Kỹ sư dữ liệu") == "Kỹ sư dữ liệu"


def test_title_patterns_match_whole_words_and_escape_regex_symbols():
    [it] = title_patterns(["it"])
    [cpp] = title_patterns(["c++ developer"])
    assert it == "(^|[^[:alnum:]])it($|[^[:alnum:]])"
    assert cpp == "(^|[^[:alnum:]])c\\+\\+\\s+developer($|[^[:alnum:]])"

    def matches(pattern: str, title: str) -> bool:
        python = pattern.replace("[:alnum:]", "0-9A-Za-z")
        return re.search(python, title, re.IGNORECASE) is not None

    assert matches(it, "IT Support Specialist") and not matches(it, "Digital Marketing")
    [java] = title_patterns(["java developer"])
    assert matches(java, "Senior Java Developer (Spring)")
    assert not matches(java, "JavaScript Developer")


# --------------------------------------------------------------------------
# Trend direction: share of all posts, later months vs earlier months
# --------------------------------------------------------------------------
def test_trend_compares_shares_not_counts():
    # Fewer posts later, but a larger share of a smaller month: rising.
    assert trend_direction(months((40, 4000), (10, 1000), (30, 3800), (18, 1100), (14, 900))) == "up"
    assert trend_direction(months((60, 3000), (50, 3000), (40, 3000), (20, 3000))) == "down"
    assert trend_direction(months((30, 3000), (31, 3000), (29, 3000), (30, 3000))) == "flat"


def test_trend_needs_enough_months_and_posts():
    assert trend_direction(months((40, 4000), (60, 4000))) == "unknown"
    assert trend_direction(months((1, 4000), (2, 4000), (3, 4000), (4, 4000))) == "unknown"


# --------------------------------------------------------------------------
# The three tools
# --------------------------------------------------------------------------
async def test_levels_report_shares_skills_per_level_and_caveats():
    tool = insights(FakeMarketStats({"data engineer": growing_role_market()}))
    outlook = tool.outlook("Data Engineer")

    text = await tool.check("levels", outlook)

    assert [level.level for level in outlook.levels] == ["junior", "middle", "senior"]
    senior = outlook.levels[-1]
    assert senior.jobs == 40 and senior.share == pytest.approx(40 / 62, abs=1e-3)
    assert senior.top_skills[:2] == ["Python", "Spark"]
    assert outlook.jobs == 113 and outlook.unknown_level == 51
    assert "senior: 40 tin" in text and "51 tin không ghi" in text
    assert any("không ghi cấp bậc" in caveat for caveat in outlook.caveats)
    assert any("intern/fresher/junior" in caveat for caveat in outlook.caveats)
    assert outlook.checked == ["levels"]


async def test_salary_keeps_currencies_apart_and_flags_foreign_pay():
    tool = insights(FakeMarketStats({"data engineer": growing_role_market()}))
    outlook = tool.outlook("data engineer")

    text = await tool.check("salary", outlook)

    assert [(b.level, b.currency, b.period) for b in outlook.salaries] == [
        ("all", "USD", "annual"),
        ("all", "VND", "monthly"),
        ("senior", "USD", "annual"),
    ]
    assert "USD/năm: trung vị 144.000" in text
    assert any("Chỉ 27" in caveat and "không quy đổi" in caveat for caveat in outlook.caveats)
    assert any("không phản ánh mức lương tại Việt Nam" in c for c in outlook.caveats)


async def test_trend_leaves_out_thin_months_and_states_the_window():
    stats = FakeMarketStats({"data engineer": growing_role_market()})
    tool = insights(stats)
    outlook = tool.outlook("data engineer")

    text = await tool.check("trend", outlook)

    assert [item.month for item in outlook.trend][0] == "2026-08"  # 2026-07 had 2 posts
    assert outlook.trend_direction == "up"
    assert outlook.window == ["2026-08", "2026-12"]
    assert "Xu hướng 5 tháng: tăng" in text
    assert any("không đủ để dự báo" in caveat for caveat in outlook.caveats)
    assert stats.calls == [("trend", title_patterns(["data engineer", "data developer"]))]
    note = outlook_note(outlook)
    assert "2026-08 1,0% → 2026-12 1,6%" in note and "xu hướng tăng" in note


async def test_a_role_no_title_matches_has_no_data():
    tool = insights(FakeMarketStats({}))
    outlook = tool.outlook("astronaut")

    text = await tool.check("trend", outlook)

    assert not tool.has_data(outlook) and outlook.trend == []
    assert "Không có tin nào" in text


# --------------------------------------------------------------------------
# The Career Advisor decides which tools to run
# --------------------------------------------------------------------------
def test_market_intent_reads_the_request():
    def intent(request: str) -> list[str]:
        return market_intent(CareerContext(request=request, cv_profile=None))

    assert intent("Nếu theo data engineer thì 5 năm nữa sẽ như thế nào?") == ["trend", "levels"]
    assert intent("Lương data engineer bao nhiêu?") == ["salary"]
    assert intent("Chất lượng CV của tôi thế nào, nên học gì?") == []
    assert intent("Tôi nên học gì tiếp theo?") == []


async def test_llm_chooses_the_market_tools_and_the_plan_cites_their_numbers():
    llm = ScriptedToolLLM(
        [
            ai_tool_calls(tool_call("CheckDemandTrend", role="data engineer", reason="tương lai")),
            ai_tool_calls(tool_call("CheckRoleLadder", role="data engineer", reason="thăng tiến")),
            ai_tool_calls(tool_call("CheckSalary", role="data engineer", reason="lương")),
            ai_tool_calls(
                tool_call(
                    "WritePlan",
                    priority_skills=["Spark", "Airflow"],
                    reason="Tin senior đòi hỏi Spark và Airflow; tỷ lệ tin tăng từ 1,0% lên 1,6%.",
                )
            ),
        ]
    )
    planner = FakeCareerAdviceService()
    agent = CareerAdvisorAgent(
        planner=planner,
        llm=llm,
        market=insights(FakeMarketStats({"data engineer": growing_role_market()})),
    )

    run = await agent.run(
        CareerContext(
            request="Nếu tôi theo data engineer thì 5 năm nữa sẽ như thế nào?",
            cv_profile=make_cv_profile(),
        ),
        ask_demand=None,
    )

    assert [step.action for step in run.outcome.steps] == [
        "CheckDemandTrend",
        "CheckRoleLadder",
        "CheckSalary",
        "WritePlan",
    ]
    assert {step.source for step in run.outcome.steps} == {DecisionSource.LLM}
    # A second role could still be checked, so the market tools stay on offer.
    offered = {tool.__name__ for tool in llm.bound_tools}
    assert {"CheckDemandTrend", "CheckRoleLadder", "CheckSalary", "WritePlan"} <= offered
    [outlook] = run.outlooks
    assert outlook.checked == ["trend", "levels", "salary"]
    notes = " ".join(planner.inputs[0].agent_notes)
    assert "data engineer: 113 tin" in notes and "xu hướng tăng" in notes
    assert "phải nói rõ là nhận định" in notes
    assert run.priority == ["Spark", "Airflow"]


async def test_llm_is_told_when_a_role_has_no_posts_and_can_try_another():
    llm = ScriptedToolLLM(
        [
            ai_tool_calls(tool_call("CheckDemandTrend", role="kỹ sư big data", reason="xu hướng")),
            ai_tool_calls(tool_call("CheckDemandTrend", role="data engineer", reason="thử tên khác")),
            ai_tool_calls(tool_call("WritePlan", priority_skills=[], reason="Theo xu hướng.")),
        ]
    )
    agent = CareerAdvisorAgent(
        planner=FakeCareerAdviceService(),
        llm=llm,
        market=insights(FakeMarketStats({"data engineer": growing_role_market()})),
    )

    run = await agent.run(
        CareerContext(request="Big data có tương lai không?", cv_profile=None),
        ask_demand=None,
    )

    first = run.outcome.steps[0]
    assert first.action == "CheckDemandTrend" and "thử tên vị trí tiếng Anh" in first.observation
    assert [outlook.role for outlook in run.outlooks] == ["data engineer"]


async def test_at_most_two_roles_per_turn():
    stats = FakeMarketStats(
        {name: growing_role_market() for name in ("data engineer", "data analyst", "devops")}
    )
    llm = ScriptedToolLLM(
        [
            ai_tool_calls(tool_call("CheckDemandTrend", role="data engineer", reason="so sánh")),
            ai_tool_calls(tool_call("CheckDemandTrend", role="data analyst", reason="so sánh")),
            # The trend of both roles is known: the trend tool is no longer
            # offered, but the ladder is, for those two roles only.
            ai_tool_calls(tool_call("CheckRoleLadder", role="devops", reason="so sánh")),
            ai_tool_calls(tool_call("WritePlan", priority_skills=[], reason="So sánh hai hướng.")),
        ]
    )
    agent = CareerAdvisorAgent(planner=FakeCareerAdviceService(), llm=llm, market=insights(stats))

    run = await agent.run(
        CareerContext(request="Data engineer hay data analyst có triển vọng hơn?", cv_profile=None),
        ask_demand=None,
    )

    assert "CheckDemandTrend" not in {tool.__name__ for tool in llm.bound_tools}
    assert run.outcome.steps[2].action == "CheckRoleLadder"
    assert "at most 2 roles" in run.outcome.steps[2].observation
    assert {step.source for step in run.outcome.steps} == {DecisionSource.LLM}
    assert [outlook.role for outlook in run.outlooks] == ["data engineer", "data analyst"]


async def test_without_an_llm_the_rules_run_the_tools_the_request_asks_for():
    stats = FakeMarketStats({"backend developer": growing_role_market()})
    planner = FakeCareerAdviceService()
    agent = CareerAdvisorAgent(planner=planner, llm=None, market=insights(stats))

    future = await agent.run(
        CareerContext(
            request="Nếu tôi theo ngành này thì 5 năm nữa sẽ như thế nào?",
            cv_profile=make_cv_profile(),
            candidate_roles=["Backend Developer"],
        ),
        ask_demand=None,
    )
    learn = await agent.run(
        CareerContext(
            request="Tôi nên học gì tiếp theo?",
            cv_profile=make_cv_profile(),
            candidate_roles=["Backend Developer"],
        ),
        ask_demand=None,
    )

    assert [s.action for s in future.outcome.steps] == [
        "CheckDemandTrend",
        "CheckRoleLadder",
        "WritePlan",
    ]
    assert {s.source for s in future.outcome.steps} == {DecisionSource.POLICY}
    assert future.outlooks[0].role == "Backend Developer"
    assert [s.action for s in learn.outcome.steps] == ["WritePlan"]
    assert learn.outlooks == []


async def test_a_store_failure_is_an_observation_and_the_plan_is_still_written():
    agent = CareerAdvisorAgent(
        planner=FakeCareerAdviceService(),
        llm=None,
        market=insights(FakeMarketStats(fail=True)),
    )

    run = await agent.run(
        CareerContext(
            request="Lương backend developer bao nhiêu?",
            cv_profile=None,
            role="backend developer",
        ),
        ask_demand=None,
    )

    assert [s.action for s in run.outcome.steps] == ["CheckSalary", "WritePlan"]
    assert "could not be read" in run.outcome.steps[0].observation
    assert run.plan is not None and run.outlooks == []


async def test_market_tools_are_not_offered_without_the_job_store():
    llm = ScriptedToolLLM(
        [ai_tool_calls(tool_call("WritePlan", priority_skills=[], reason="Không có số liệu."))]
    )
    agent = CareerAdvisorAgent(planner=FakeCareerAdviceService(), llm=llm, market=None)

    run = await agent.run(
        CareerContext(
            request="5 năm nữa data engineer thế nào?",
            cv_profile=None,
            market_skills=["Spark"],
        ),
        ask_demand=lambda skills, reason: None,  # type: ignore[arg-type]
    )

    names = {tool.__name__ for tool in llm.bound_tools}
    assert "CheckDemandTrend" not in names and "CheckMarketDemand" in names
    assert run.outlooks == []


def test_role_market_default_is_empty():
    market = RoleMarket()
    assert market.levels == [] and market.salary.stated == 0

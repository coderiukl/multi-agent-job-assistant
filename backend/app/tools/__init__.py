"""Tools: components that do one thing, usually with one LLM call or with
rules, and do not decide what to do next. Agents (``app.agents``) call them.

    cv_extractor          CV file text -> structured CV profile (LLM)
    candidate_profiler    CV profile -> target roles, level, search queries
    cv_quality            CV quality review (LLM)
    cv_search             search the CV text for evidence (rules)
    jd_parser             job post -> requirement list and data quality (rules)
    match_scorer          CV x job -> fit score with requirement evidence (LLM)
    market_insights       a role's jobs per level, salaries, monthly trend (SQL)
    career_plan_writer    career roadmap (LLM)
    cover_letter_drafter  cover letter draft (LLM)
    answer_composer       the final reply to the user (LLM, rules fallback)
"""

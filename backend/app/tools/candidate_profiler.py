"""Candidate profiler (a tool of the CV Agent): turns a parsed CV into a
search-ready profile.

The LLM decides which roles and level the CV supports and writes the search
queries; the years of experience and the location are computed in code. If
the LLM call fails, a rule-based profile keeps the workflow going.
"""

import asyncio
import json
import logging
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel

from app.prompts.candidate_profiler import CANDIDATE_PROFILER_PROMPT
from app.schemas.cv_profile import CVProfile
from app.schemas.job import SeniorityLevel, normalize_single_line
from app.schemas.recommendation import CandidateProfile, CandidateProfileDraft
from app.services.job_matching_context import calculate_total_experience_years
from app.utils.cv_privacy import cv_profile_for_llm

logger = logging.getLogger(__name__)

MAX_CORE_SKILLS = 12


def _unique(values: list[str | None], *, limit: int) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not value:
            continue
        normalized = normalize_single_line(value)
        key = normalized.casefold()
        if not normalized or key in seen:
            continue
        seen.add(key)
        result.append(normalized)
        if len(result) >= limit:
            break
    return result


def seniority_from_years(
    years: float | None, *, has_experience: bool
) -> SeniorityLevel:
    if not has_experience:
        return SeniorityLevel.FRESHER
    if years is None:
        return SeniorityLevel.JUNIOR
    if years < 1:
        return SeniorityLevel.FRESHER
    if years < 3:
        return SeniorityLevel.JUNIOR
    if years < 5:
        return SeniorityLevel.MIDDLE
    if years < 8:
        return SeniorityLevel.SENIOR
    return SeniorityLevel.LEAD


class CandidateProfiler:
    def __init__(
        self,
        *,
        llm: BaseChatModel | None,
        structured_output_method: str = "function_calling",
        timeout_seconds: float = 60.0,
    ) -> None:
        self._structured_llm = (
            llm.with_structured_output(
                CandidateProfileDraft, method=structured_output_method
            )
            if llm is not None
            else None
        )
        self._timeout_seconds = timeout_seconds

    async def profile(self, cv_profile: CVProfile) -> CandidateProfile:
        years = calculate_total_experience_years(cv_profile)
        location = cv_profile.personal_information.location

        draft = await self._ask_llm(cv_profile, years=years, location=location)
        if draft is not None:
            return CandidateProfile(
                **self._clean(draft).model_dump(),
                years_of_experience=years,
                location=location,
                source="llm",
            )

        return self.rule_profile(cv_profile, years=years, location=location)

    async def _ask_llm(
        self, cv_profile: CVProfile, *, years: float | None, location: str | None
    ) -> CandidateProfileDraft | None:
        if self._structured_llm is None:
            return None

        prompt = CANDIDATE_PROFILER_PROMPT.invoke(
            {
                "cv_profile": json.dumps(
                    cv_profile_for_llm(cv_profile, purpose="analysis"),
                    ensure_ascii=False,
                ),
                "years_of_experience": "unknown" if years is None else f"{years:g}",
                "location": location or "unknown",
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
                    if isinstance(result, CandidateProfileDraft)
                    else CandidateProfileDraft.model_validate(result)
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Candidate profiler LLM call failed",
                    extra={"attempt": attempt + 1, "error_type": type(exc).__name__},
                )
        return None

    @staticmethod
    def _clean(draft: CandidateProfileDraft) -> CandidateProfileDraft:
        queries = _unique(list(draft.search_queries), limit=3) or _unique(
            list(draft.target_roles), limit=1
        )
        return draft.model_copy(
            update={
                "target_roles": _unique(list(draft.target_roles), limit=3),
                "core_skills": _unique(list(draft.core_skills), limit=MAX_CORE_SKILLS),
                "search_queries": queries,
            }
        )

    @staticmethod
    def rule_profile(
        cv_profile: CVProfile,
        *,
        years: float | None = None,
        location: str | None = None,
    ) -> CandidateProfile:
        """Deterministic profile, used when the LLM is unavailable."""
        if years is None:
            years = calculate_total_experience_years(cv_profile)
        if location is None:
            location = cv_profile.personal_information.location

        has_experience = bool(cv_profile.work_experiences)
        project_skills = [
            technology
            for project in cv_profile.projects
            for technology in project.technologies
        ]
        core_skills = _unique(
            [*project_skills, *cv_profile.skills], limit=MAX_CORE_SKILLS
        )

        roles = _unique(
            [experience.job_title for experience in cv_profile.work_experiences],
            limit=2,
        )
        if not roles:
            field = next(
                (
                    education.field_of_study
                    for education in cv_profile.educations
                    if education.field_of_study
                ),
                None,
            )
            roles = [f"{field} Intern"] if field else ["Software Engineer"]

        seniority = seniority_from_years(years, has_experience=has_experience)
        top_skills = " ".join(core_skills[:2])
        queries = _unique(
            [f"{role} {top_skills}".strip() for role in roles] + roles, limit=3
        )

        experience_text = (
            f"khoảng {years:g} năm kinh nghiệm"
            if years
            else "chưa có kinh nghiệm làm việc chính thức"
        )
        missing: list[str] = []
        if not cv_profile.skills:
            missing.append("CV chưa liệt kê kỹ năng.")
        if not cv_profile.work_experiences and not cv_profile.projects:
            missing.append("CV chưa có kinh nghiệm làm việc hay dự án.")
        if not cv_profile.educations:
            missing.append("CV chưa có thông tin học vấn.")

        return CandidateProfile(
            headline=f"{roles[0]}, {experience_text}",
            target_roles=roles,
            seniority=seniority,
            core_skills=core_skills,
            domains=[],
            search_queries=queries,
            strengths=[f"Có kỹ năng {skill}" for skill in core_skills[:3]],
            missing_information=missing,
            years_of_experience=years,
            location=location,
            source="rules",
        )

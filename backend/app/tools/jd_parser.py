"""JD parser (a tool of the Job Search and Matching agents): turns job posts
into requirement lists and judges them.

For every job the Job Search Agent found or the user named, the tool
extracts the normalized requirements the Matching Agent will assess (the
same extraction the matching service uses, so the requirement ids agree),
marks which ones are mandatory or state a minimum number of years, and
decides whether the JD holds enough data to be matched. A JD with too
little data would produce a score that says nothing, so it is reported
instead of matched.

The tool is deterministic: parsing and the quality rules need no LLM.
"""

from collections.abc import Sequence

from app.schemas.recommendation import FoundJob, JDQuality, ParsedJob, ParsedRequirement
from app.services.job_matching import is_mandatory_requirement, required_years
from app.services.job_matching_context import build_job_requirements

MIN_DESCRIPTION_CHARS = 200
MIN_REQUIREMENTS = 3


class JDParser:
    def __init__(
        self,
        *,
        min_description_chars: int = MIN_DESCRIPTION_CHARS,
        min_requirements: int = MIN_REQUIREMENTS,
    ) -> None:
        self._min_description_chars = min_description_chars
        self._min_requirements = min_requirements

    def parse(self, found: FoundJob) -> ParsedJob:
        job = found.job
        try:
            requirements = build_job_requirements(job.to_match_target())
        except ValueError:
            requirements = []

        parsed = [
            ParsedRequirement(
                requirement_id=item.requirement_id,
                dimension=item.dimension,
                text=item.text,
                mandatory=is_mandatory_requirement(item.text),
                min_years=required_years(item.text),
            )
            for item in requirements
        ]

        description_chars = len((job.description or "").strip())
        issues: list[str] = []
        if description_chars < self._min_description_chars:
            issues.append(
                f"Mô tả công việc quá ngắn ({description_chars} ký tự, cần ít nhất "
                f"{self._min_description_chars})."
            )
        if len(parsed) < self._min_requirements:
            issues.append(
                f"Chỉ trích xuất được {len(parsed)} yêu cầu (cần ít nhất "
                f"{self._min_requirements})."
            )

        dimensions = list(dict.fromkeys(item.dimension for item in parsed))
        # A short post with a long skill list is still matchable; a post with
        # almost no requirement is not.
        is_sufficient = len(parsed) >= self._min_requirements and (
            description_chars >= self._min_description_chars
            or len(parsed) >= 2 * self._min_requirements
        )
        return ParsedJob(
            job=job,
            search_round=found.search_round,
            search_rank=found.search_rank,
            search_score=found.search_score,
            requirements=parsed,
            quality=JDQuality(
                description_chars=description_chars,
                requirement_count=len(parsed),
                skill_count=len(job.skills),
                dimensions=dimensions,
                is_sufficient=is_sufficient,
                issues=issues,
            ),
        )

    def parse_many(self, jobs: Sequence[FoundJob]) -> list[ParsedJob]:
        return [self.parse(found) for found in jobs]

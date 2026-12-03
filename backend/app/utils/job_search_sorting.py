from datetime import UTC, datetime

from app.schemas.job import SeniorityLevel
from app.schemas.job_search import JobSearchHit, JobSearchSort


def sort_job_search_hits(
    hits: list[JobSearchHit],
    sort: JobSearchSort,
    *,
    prioritize_known_seniority: bool = False,
) -> list[JobSearchHit]:
    """Order hits by relevance (final score) or recency.

    ``prioritize_known_seniority`` puts jobs whose seniority is known before
    ``unknown`` ones. Callers enable it only when the search filters by
    seniority: there an ``unknown`` job merely *might* match. Without such a
    filter the tier would rank by data completeness instead of relevance, and
    since completeness differs per source (some sources never state a level)
    it would push whole sources down regardless of their score.
    """

    def known_tier(hit: JobSearchHit) -> bool:
        return (
            prioritize_known_seniority
            and hit.job.seniority_level != SeniorityLevel.UNKNOWN
        )

    if sort == JobSearchSort.NEWEST:
        return sorted(
            hits,
            key=lambda hit: (
                known_tier(hit),
                _job_timestamp(hit.job.posted_at, hit.job.crawled_at),
                hit.score.final,
                hit.job.job_id,
            ),
            reverse=True,
        )

    return sorted(
        hits,
        key=lambda hit: (
            known_tier(hit),
            hit.score.final,
            _job_timestamp(hit.job.posted_at, hit.job.crawled_at),
            hit.job.job_id,
        ),
        reverse=True,
    )


def _job_timestamp(posted_at: datetime | None, crawled_at: datetime) -> float:
    value = posted_at or crawled_at
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    else:
        value = value.astimezone(UTC)

    return value.timestamp()

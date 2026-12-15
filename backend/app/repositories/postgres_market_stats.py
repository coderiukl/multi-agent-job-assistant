"""Read-only market statistics over the ``jobs`` table, for the Career
Advisor's market tools (``app.tools.market_insights``).

A job belongs to a role when its title matches one of the patterns
(case-insensitive regexes that match the role's words as whole words).
Every query only reads and aggregates; nothing is written.
"""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import String, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import SQLAlchemyError

from app.core.exceptions import StorageException
from app.database.session import JobSessionFactory
from app.schemas.recommendation import SalaryBand
from app.tools.market_insights import LevelCount, MonthCount, SalaryRows

PATTERNS = bindparam("patterns", type_=ARRAY(String))

LEVELS_SQL = text(
    """
    SELECT seniority_level AS level, count(*) AS jobs
    FROM jobs
    WHERE title ~* ANY(:patterns)
    GROUP BY seniority_level
    """
).bindparams(PATTERNS)

LEVEL_SKILLS_SQL = text(
    """
    SELECT j.seniority_level AS level, s.skill AS skill, count(*) AS jobs
    FROM jobs AS j
    CROSS JOIN LATERAL jsonb_array_elements_text(j.skills) AS s(skill)
    WHERE j.title ~* ANY(:patterns)
    GROUP BY j.seniority_level, s.skill
    ORDER BY jobs DESC
    """
).bindparams(PATTERNS)

# The midpoint of the stated range (or the one bound stated), per level and
# for every level together ("all"); currencies and pay periods stay apart.
SALARY_SQL = text(
    """
    WITH stated AS (
        SELECT
            seniority_level AS level,
            salary_currency AS currency,
            salary_period AS period,
            (COALESCE(salary_min, salary_max) + COALESCE(salary_max, salary_min)) / 2
                AS mid
        FROM jobs
        WHERE title ~* ANY(:patterns)
          AND salary_currency IS NOT NULL
          AND (salary_min IS NOT NULL OR salary_max IS NOT NULL)
    )
    SELECT
        COALESCE(level, 'all') AS level,
        currency,
        period,
        count(*) AS jobs,
        percentile_cont(0.25) WITHIN GROUP (ORDER BY mid) AS p25,
        percentile_cont(0.5) WITHIN GROUP (ORDER BY mid) AS median,
        percentile_cont(0.75) WITHIN GROUP (ORDER BY mid) AS p75
    FROM stated
    GROUP BY GROUPING SETS ((currency, period), (level, currency, period))
    HAVING count(*) >= :min_jobs
    """
).bindparams(PATTERNS)

STATED_SQL = text(
    """
    SELECT count(*)
    FROM jobs
    WHERE title ~* ANY(:patterns)
      AND salary_currency IS NOT NULL
      AND (salary_min IS NOT NULL OR salary_max IS NOT NULL)
    """
).bindparams(PATTERNS)

# Every job posted each month, and those of the role: the share, not the
# count, is comparable between months, because crawl volume varies.
MONTHLY_SQL = text(
    """
    SELECT
        to_char(date_trunc('month', posted_at), 'YYYY-MM') AS month,
        count(*) FILTER (WHERE title ~* ANY(:patterns)) AS jobs,
        count(*) AS total
    FROM jobs
    WHERE posted_at >= :since
    GROUP BY 1
    ORDER BY 1
    """
).bindparams(PATTERNS)


class PostgresMarketStats:
    def __init__(self, session_factory: JobSessionFactory) -> None:
        self._session_factory = session_factory

    async def level_counts(self, patterns: Sequence[str]) -> list[LevelCount]:
        if not patterns:
            return []
        try:
            async with self._session_factory() as session:
                levels = (
                    await session.execute(LEVELS_SQL, {"patterns": list(patterns)})
                ).all()
                skills = (
                    await session.execute(
                        LEVEL_SKILLS_SQL, {"patterns": list(patterns)}
                    )
                ).all()
        except SQLAlchemyError as exc:
            raise StorageException(
                message="Market statistics could not be read from PostgreSQL."
            ) from exc
        by_level: dict[str, list[tuple[str, int]]] = {}
        for row in skills:
            by_level.setdefault(row.level, []).append((row.skill, int(row.jobs)))
        return [
            LevelCount(
                level=row.level,
                jobs=int(row.jobs),
                skills=by_level.get(row.level, [])[:30],
            )
            for row in levels
        ]

    async def salary_bands(
        self, patterns: Sequence[str], *, min_jobs: int
    ) -> SalaryRows:
        if not patterns:
            return SalaryRows(bands=[], stated=0)
        params = {"patterns": list(patterns), "min_jobs": min_jobs}
        try:
            async with self._session_factory() as session:
                rows = (await session.execute(SALARY_SQL, params)).all()
                stated = await session.scalar(
                    STATED_SQL, {"patterns": list(patterns)}
                )
        except SQLAlchemyError as exc:
            raise StorageException(
                message="Salary statistics could not be read from PostgreSQL."
            ) from exc
        return SalaryRows(
            bands=[
                SalaryBand(
                    level=row.level,
                    currency=row.currency,
                    period=row.period,
                    jobs=int(row.jobs),
                    p25=float(row.p25),
                    median=float(row.median),
                    p75=float(row.p75),
                )
                for row in rows
            ],
            stated=int(stated or 0),
        )

    async def monthly_counts(
        self, patterns: Sequence[str], *, since: datetime
    ) -> list[MonthCount]:
        if not patterns:
            return []
        try:
            async with self._session_factory() as session:
                rows = (
                    await session.execute(
                        MONTHLY_SQL, {"patterns": list(patterns), "since": since}
                    )
                ).all()
        except SQLAlchemyError as exc:
            raise StorageException(
                message="Monthly job counts could not be read from PostgreSQL."
            ) from exc
        return [
            MonthCount(month=row.month, jobs=int(row.jobs), total=int(row.total))
            for row in rows
        ]

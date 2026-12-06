import asyncio
import logging
import re
from datetime import UTC, datetime
from typing import cast

from app.core.exceptions import ExternalServiceException
from app.repositories.postgres_job_search import PostgresJobSearchRepository
from app.schemas.job import NormalizedJob, SeniorityLevel, normalize_single_line
from app.schemas.job_search import (
    JobSearchHit,
    JobSearchPlan,
    JobSearchRequest,
    JobSearchResult,
    JobSearchScore,
    JobSearchStrategy,
    JobVectorSearchHit,
)
from app.schemas.job_search_context import JobSearchContext
from app.services.job_search_query_analyzer import JobSearchQueryAnalyzer
from app.utils.job_deduplication import (
    build_job_deduplication_key,
    normalize_job_location,
)
from app.utils.job_search_sorting import sort_job_search_hits
from app.utils.skill_keys import skill_key
from app.vectorstores.base import JobVectorIndex

LOGGER = logging.getLogger(__name__)

MAX_CANDIDATE_LIMIT = 500

SEMANTIC_WEIGHT = 0.60
KEYWORD_WEIGHT = 0.30
FRESHNESS_WEIGHT = 0.10

FRESHNESS_WINDOW_DAYS = 90.0
FALLBACK_KEYWORD_LIMIT = 20
FALLBACK_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "at",
        "cho",
        "cong",
        "công",
        "find",
        "in",
        "job",
        "lam",
        "làm",
        "o",
        "ở",
        "the",
        "tim",
        "tìm",
        "to",
        "viec",
        "việc",
        "work",
    }
)


class HybridJobSearchService:
    def __init__(
        self,
        *,
        query_analyzer: JobSearchQueryAnalyzer,
        repository: PostgresJobSearchRepository,
        vector_index: JobVectorIndex,
        candidate_limit: int = 100,
    ) -> None:
        if not 1 <= candidate_limit <= MAX_CANDIDATE_LIMIT:
            raise ValueError(
                f"candidate_limit must be between 1 and {MAX_CANDIDATE_LIMIT}."
            )

        self._query_analyzer = query_analyzer
        self._repository = repository
        self._vector_index = vector_index
        self._candidate_limit = candidate_limit

    async def search(
        self, request: JobSearchRequest, *, context: JobSearchContext | None = None
    ) -> JobSearchResult:
        try:
            plan = await self._query_analyzer.analyze(request, context=context)
        except asyncio.CancelledError:
            raise
        except ExternalServiceException as exc:
            plan = self._build_fallback_plan(request)
            LOGGER.warning(
                "Job query analysis failed; using direct search plan",
                extra={"error_type": type(exc).__name__},
                exc_info=exc,
            )

        retrieval_limit = self._resolve_retrieval_limit(request)

        postgres_result, semantic_result = await asyncio.gather(
            self._repository.search_candidates(
                plan=plan,
                limit=retrieval_limit,
            ),
            self._vector_index.search_jobs(
                query=plan.semantic_query,
                limit=retrieval_limit,
                filters=plan.filters,
            ),
            return_exceptions=True,
        )

        if isinstance(postgres_result, BaseException):
            raise postgres_result

        postgres_jobs = cast(list[NormalizedJob], postgres_result)

        semantic_available = True

        if isinstance(semantic_result, BaseException):
            if isinstance(semantic_result, asyncio.CancelledError):
                raise semantic_result

            semantic_available = False
            semantic_hits: list[JobVectorSearchHit] = []

            LOGGER.warning(
                "Semantic job retrieval failed; falling back to PostgreSQL candidates",
                extra={
                    "error_type": type(semantic_result).__name__,
                },
                exc_info=semantic_result,
            )

        else:
            semantic_hits = cast(list[JobVectorSearchHit], semantic_result)

        semantic_jobs = await self._load_semantic_jobs(
            plan=plan,
            semantic_hits=semantic_hits,
        )

        semantic_scores = self._build_semantic_scores(semantic_hits)

        merged_jobs = self._merge_jobs(
            postgres_jobs=postgres_jobs,
            semantic_jobs=semantic_jobs,
        )

        ranked_hits = [
            self._build_search_hit(
                job=job,
                plan=plan,
                semantic_score=semantic_scores.get(job.job_id),
                semantic_available=semantic_available,
            )
            for job in merged_jobs
        ]

        deduplicated_hits = self._deduplicate_hits(ranked_hits)

        sorted_hits = self._sort_hits(
            hits=deduplicated_hits,
            plan=plan,
        )

        total = len(sorted_hits)
        retrieved_count = len(merged_jobs)
        page_end = request.page * request.page_size
        retrieval_window_saturated = (
            len(postgres_jobs) >= retrieval_limit
            or len(semantic_hits) >= retrieval_limit
        )
        # A saturated window only means "more may exist" if the next page
        # would be retrieved with a larger window; at MAX_CANDIDATE_LIMIT no
        # further page can ever be served (BUG-031: infinite "load more").
        next_retrieval_limit = self._resolve_retrieval_limit(
            request.model_copy(update={"page": request.page + 1})
        )
        has_more = page_end < total or (
            retrieval_window_saturated and next_retrieval_limit > retrieval_limit
        )

        page_items = self._paginate_hits(
            hits=sorted_hits,
            page=request.page,
            page_size=request.page_size,
        )

        strategy = (
            JobSearchStrategy.HYBRID
            if semantic_available
            else JobSearchStrategy.POSTGRES
        )

        LOGGER.info(
            "Hybrid job search completed",
            extra={
                "query": request.query,
                "strategy": strategy.value,
                "postgres_candidates": len(postgres_jobs),
                "semantic_candidates": len(semantic_jobs),
                "merged_candidates": len(merged_jobs),
                "deduplicated_candidates": total,
                "page": request.page,
                "page_size": request.page_size,
            },
        )

        return JobSearchResult(
            query=request.query,
            strategy=strategy,
            total=total,
            page=request.page,
            page_size=request.page_size,
            retrieved_count=retrieved_count,
            has_more=has_more,
            items=page_items,
            applied_filters=plan.filters,
        )

    @classmethod
    def _build_fallback_plan(cls, request: JobSearchRequest) -> JobSearchPlan:
        keywords: list[str] = []
        seen: set[str] = set()

        for token in re.findall(r"[^\W_]+", request.query, flags=re.UNICODE):
            key = token.casefold()

            if len(key) < 2 or key in FALLBACK_STOPWORDS or key in seen:
                continue

            seen.add(key)
            keywords.append(token)

            if len(keywords) >= FALLBACK_KEYWORD_LIMIT:
                break

        return JobSearchPlan(
            original_query=request.query,
            semantic_query=request.query,
            keywords=keywords,
            filters=request.filters,
            strategy=JobSearchStrategy.HYBRID,
            sort=request.sort,
            confidence=0.0,
        )

    async def _load_semantic_jobs(
        self, *, plan: JobSearchPlan, semantic_hits: list[JobVectorSearchHit]
    ) -> list[NormalizedJob]:
        if not semantic_hits:
            return []

        job_ids = list(dict.fromkeys(hit.job_id for hit in semantic_hits))

        return await self._repository.get_by_ids(
            job_ids=job_ids,
            plan=plan,
        )

    @classmethod
    def _build_semantic_scores(cls, hits: list[JobVectorSearchHit]) -> dict[str, float]:
        scores: dict[str, float] = {}

        for hit in hits:
            normalized_score = cls._normalize_semantic_score(hit.score)

            previous_score = scores.get(hit.job_id)

            if previous_score is None or normalized_score > previous_score:
                scores[hit.job_id] = normalized_score

        return scores

    @staticmethod
    def _merge_jobs(
        *,
        postgres_jobs: list[NormalizedJob],
        semantic_jobs: list[NormalizedJob],
    ) -> list[NormalizedJob]:
        jobs_by_id: dict[str, NormalizedJob] = {}

        for job in postgres_jobs:
            jobs_by_id[job.job_id] = job

        for job in semantic_jobs:
            jobs_by_id[job.job_id] = job

        return list(jobs_by_id.values())

    def _build_search_hit(
        self,
        *,
        job: NormalizedJob,
        plan: JobSearchPlan,
        semantic_score: float | None,
        semantic_available: bool = True,
    ) -> JobSearchHit:
        keyword_score, matched_terms = self._calculate_keyword_score(
            job=job,
            keywords=plan.keywords,
        )

        freshness_score = self._calculate_freshness_score(job)

        final_score = self._calculate_final_score(
            semantic_score=semantic_score,
            keyword_score=keyword_score,
            freshness_score=freshness_score,
            semantic_available=semantic_available,
        )

        reasons = self._build_reasons(
            job=job,
            plan=plan,
            semantic_score=semantic_score,
            matched_terms=matched_terms,
            freshness_score=freshness_score,
        )

        return JobSearchHit(
            job=job,
            score=JobSearchScore(
                semantic=semantic_score,
                keyword=keyword_score,
                filter_match=self._calculate_filter_match(job=job, plan=plan),
                freshness=freshness_score,
                final=final_score,
            ),
            matched_terms=matched_terms,
            reasons=reasons,
        )

    @classmethod
    def _calculate_keyword_score(
        cls, *, job: NormalizedJob, keywords: list[str]
    ) -> tuple[float, list[str]]:
        if not keywords:
            return 0.0, []

        title_and_skills = normalize_single_line(
            " ".join(
                [
                    job.title,
                    *job.skills,
                ]
            )
        ).casefold()

        complete_text = normalize_single_line(
            " ".join(
                [
                    job.title,
                    job.company,
                    job.description,
                    job.location or "",
                    *job.skills,
                ]
            )
        ).casefold()

        accumulated_score = 0.0
        matched_terms: list[str] = []

        for keyword in keywords:
            normalized_keyword = normalize_single_line(keyword).casefold()

            if not normalized_keyword:
                continue

            if cls._contains_term(
                text=title_and_skills,
                term=normalized_keyword,
            ):
                accumulated_score += 1.0
                matched_terms.append(keyword)
                continue

            if cls._contains_term(
                text=complete_text,
                term=normalized_keyword,
            ):
                accumulated_score += 0.5
                matched_terms.append(keyword)

        score = accumulated_score / len(keywords)

        return (cls._clamp_score(score), list(dict.fromkeys(matched_terms)))

    @staticmethod
    def _contains_term(*, text: str, term: str) -> bool:
        pattern = rf"(?<!\w){re.escape(term)}(?!\w)"

        return re.search(pattern, text, flags=re.IGNORECASE) is not None

    @classmethod
    def _calculate_freshness_score(cls, job: NormalizedJob) -> float:
        posted_at = job.posted_at

        if posted_at is None:
            return 0.2

        normalized_posted_at = cls._ensure_utc(posted_at)

        age_seconds = max(
            0.0, (datetime.now(UTC) - normalized_posted_at).total_seconds()
        )

        age_days = age_seconds / 86_400.0

        score = 1.0 - age_days / FRESHNESS_WINDOW_DAYS

        return cls._clamp_score(score)

    @classmethod
    def _calculate_final_score(
        cls,
        *,
        semantic_score: float | None,
        keyword_score: float,
        freshness_score: float,
        semantic_available: bool = True,
    ) -> float:
        """One formula for every candidate of a search (BUG-013).

        When Qdrant answered, a PostgreSQL-only candidate was *not* among the
        semantic top-k, so its semantic contribution is 0 on the same scale
        as the semantic hits, instead of being re-weighted onto a different
        scale that let it outrank a 0.95 semantic hit. Only when semantic
        retrieval is unavailable for the whole search are keyword/freshness
        re-weighted (all candidates then share that scale).
        """
        if semantic_score is None and not semantic_available:
            score = keyword_score * 0.75 + freshness_score * 0.25

            return cls._round_score(score)

        score = (
            (semantic_score or 0.0) * SEMANTIC_WEIGHT
            + keyword_score * KEYWORD_WEIGHT
            + freshness_score * FRESHNESS_WEIGHT
        )

        return cls._round_score(score)

    @staticmethod
    def _filter_checks(
        job: NormalizedJob, plan: JobSearchPlan
    ) -> dict[str, bool | None]:
        """Per active filter: True = job explicitly matches, None = unknown."""
        filters = plan.filters
        checks: dict[str, bool | None] = {}

        if filters.locations:
            job_location = normalize_job_location(job.location)
            checks["location"] = (
                None
                if not job_location
                else any(
                    normalize_job_location(location) in job_location
                    for location in filters.locations
                )
            )
        if filters.seniority_levels:
            checks["seniority"] = (
                None
                if job.seniority_level == SeniorityLevel.UNKNOWN
                else job.seniority_level in filters.seniority_levels
            )
        if filters.work_modes:
            work_mode = getattr(job, "work_mode", None)
            checks["work_mode"] = (
                None
                if work_mode in (None, "unknown")
                else work_mode in filters.work_modes
            )
        if filters.skills:
            job_skills = {skill_key(skill) for skill in job.skills}
            checks["skills"] = any(
                skill_key(skill) in job_skills
                for skill in filters.skills
            )
        return checks

    @classmethod
    def _calculate_filter_match(
        cls, *, job: NormalizedJob, plan: JobSearchPlan
    ) -> float:
        """Share of active filters the job explicitly satisfies (unknown = 0.5)."""
        checks = cls._filter_checks(job, plan)
        if not checks:
            return 1.0
        points = sum(1.0 if value else 0.5 if value is None else 0.0
                     for value in checks.values())
        return round(points / len(checks), 6)

    @staticmethod
    def _build_reasons(
        *,
        job: NormalizedJob,
        plan: JobSearchPlan,
        semantic_score: float | None,
        matched_terms: list[str],
        freshness_score: float,
    ) -> list[str]:
        reasons: list[str] = []

        if semantic_score is not None and semantic_score >= 0.75:
            reasons.append("Nội dung công việc phù hợp cao với yêu cầu tìm kiếm.")

        elif semantic_score is not None and semantic_score >= 0.50:
            reasons.append("Nội dung công việc có liên quan đến yêu cầu tìm kiếm.")

        if matched_terms:
            reasons.append("Khớp từ khóa: " + ", ".join(matched_terms[:5]) + ".")

        # Only claim a filter match the job data actually supports (BUG-031).
        checks = HybridJobSearchService._filter_checks(job, plan)

        if checks.get("location"):
            reasons.append("Phù hợp với địa điểm yêu cầu.")

        if checks.get("seniority"):
            reasons.append("Phù hợp với cấp độ kinh nghiệm được yêu cầu.")

        if freshness_score >= 0.70:
            reasons.append("Công việc được đăng gần đây.")

        if not reasons:
            reasons.append("Phù hợp với các bộ lọc tìm kiếm.")

        return reasons

    @classmethod
    def _deduplicate_hits(cls, hits: list[JobSearchHit]) -> list[JobSearchHit]:
        best_hits: dict[str, JobSearchHit] = {}

        for hit in hits:
            key = build_job_deduplication_key(hit.job)

            current = best_hits.get(key)

            if current is None or cls._is_better_hit(
                candidate=hit,
                current=current,
            ):
                best_hits[key] = hit

        return list(best_hits.values())

    @classmethod
    def _is_better_hit(
        cls,
        *,
        candidate: JobSearchHit,
        current: JobSearchHit,
    ) -> bool:
        candidate_priority = (
            candidate.score.final,
            cls._job_timestamp(candidate.job),
            len(candidate.job.description),
        )

        current_priority = (
            current.score.final,
            cls._job_timestamp(current.job),
            len(current.job.description),
        )

        return candidate_priority > current_priority

    @classmethod
    def _sort_hits(
        cls, *, hits: list[JobSearchHit], plan: JobSearchPlan
    ) -> list[JobSearchHit]:
        return sort_job_search_hits(
            hits,
            plan.sort,
            prioritize_known_seniority=bool(plan.filters.seniority_levels),
        )

    @staticmethod
    def _paginate_hits(
        *,
        hits: list[JobSearchHit],
        page: int,
        page_size: int,
    ) -> list[JobSearchHit]:
        start = (page - 1) * page_size
        end = start + page_size

        return hits[start:end]

    def _resolve_retrieval_limit(self, request: JobSearchRequest) -> int:
        required_candidates = request.page * request.page_size * 3

        return min(
            MAX_CANDIDATE_LIMIT,
            max(
                self._candidate_limit,
                required_candidates,
            ),
        )

    @classmethod
    def _job_timestamp(cls, job: NormalizedJob) -> float:
        timestamp_source = job.posted_at or job.crawled_at

        return cls._ensure_utc(timestamp_source).timestamp()

    @staticmethod
    def _ensure_utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)

        return value.astimezone(UTC)

    @staticmethod
    def _normalize_semantic_score(score: float) -> float:
        return max(
            0.0,
            min(1.0, float(score)),
        )

    @staticmethod
    def _clamp_score(score: float) -> float:
        return max(
            0.0,
            min(1.0, float(score)),
        )

    @classmethod
    def _round_score(cls, score: float) -> float:
        return round(cls._clamp_score(score), 6)

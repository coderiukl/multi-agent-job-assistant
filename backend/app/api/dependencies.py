import logging
import threading
from functools import lru_cache
from typing import Annotated

from fastapi import Depends
from langchain_core.embeddings import Embeddings
from langchain_core.language_models.chat_models import BaseChatModel
from langgraph.graph.state import CompiledStateGraph
from qdrant_client import AsyncQdrantClient
from sqlalchemy.ext.asyncio import AsyncEngine

from app.agents import (
    CareerAdvisorAgent,
    CoverLetterWriterAgent,
    CVAgent,
    JobSearchAgent,
    MatchingAgent,
    OrchestratorAgent,
    ReviewerAgent,
)
from app.core.config import get_settings
from app.database import (
    JobSessionFactory,
    create_job_database_engine,
    create_job_session_factory,
)
from app.embeddings import EmbeddingFactory
from app.graphs.recommendation import RecommendationNodes, build_recommendation_graph
from app.llm import LLMFactory
from app.repositories.cv import CVRepository, LocalJsonCVRepository
from app.repositories.postgres_job_search import PostgresJobSearchRepository
from app.repositories.postgres_market_stats import PostgresMarketStats
from app.repositories.recommendation_run import (
    LocalJsonRecommendationRunRepository,
    RecommendationRunRepository,
)
from app.services.career_advice import CareerAdviceService
from app.services.cover_letter import CoverLetterService
from app.services.cv_analysis import CVAnalysisService
from app.services.cv_ingestion import CVIngestionService
from app.services.cv_processing import CVProcessingService
from app.services.job_matching import JobMatchingService
from app.services.job_search import HybridJobSearchService
from app.services.job_search_query_analyzer import JobSearchQueryAnalyzer
from app.services.pdf import (
    NativePdfTextExtractor,
    PdfInspector,
    PdfOcrExtractor,
    PdfTextMerger,
)
from app.services.recommendation import RecommendationRunService, StoredCVReparser
from app.services.storage import LocalStorageService, StorageService
from app.tools.answer_composer import AnswerComposer
from app.tools.candidate_profiler import CandidateProfiler
from app.tools.career_plan_writer import CareerPlanWriter
from app.tools.cover_letter_drafter import CoverLetterDrafter
from app.tools.cv_extractor import CVExtractor
from app.tools.cv_quality import CVQualityAssessor
from app.tools.market_insights import MarketInsights
from app.tools.match_scorer import JobMatchScorer
from app.vectorstores import QdrantJobVectorIndex, create_qdrant_client

logger = logging.getLogger(__name__)


@lru_cache
def get_storage_service() -> StorageService:
    return LocalStorageService(get_settings())


@lru_cache
def get_cv_repository() -> CVRepository:
    return LocalJsonCVRepository(get_settings())


@lru_cache
def get_pdf_inspector() -> PdfInspector:
    return PdfInspector(get_settings())


@lru_cache
def get_native_pdf_text_extractor() -> NativePdfTextExtractor:
    return NativePdfTextExtractor(get_settings())


@lru_cache
def get_pdf_ocr_extractor() -> PdfOcrExtractor:
    return PdfOcrExtractor(get_settings())


@lru_cache
def get_pdf_text_merger() -> PdfTextMerger:
    return PdfTextMerger()


@lru_cache
def get_chat_model() -> BaseChatModel:
    return LLMFactory.create_chat_model(get_settings())


@lru_cache
def get_cv_quality_assessor() -> CVQualityAssessor:
    return CVQualityAssessor(llm=get_chat_model(), settings=get_settings())


@lru_cache
def get_cv_analysis_service() -> CVAnalysisService:
    return CVAnalysisService(agent=get_cv_quality_assessor())


CVAnalysisServiceDependency = Annotated[
    CVAnalysisService,
    Depends(get_cv_analysis_service),
]


@lru_cache
def get_career_plan_writer() -> CareerPlanWriter:
    return CareerPlanWriter(
        llm=get_chat_model(),
        settings=get_settings(),
    )


@lru_cache
def get_career_advice_service() -> CareerAdviceService:
    return CareerAdviceService(
        agent=get_career_plan_writer(),
    )


CareerAdviceServiceDependency = Annotated[
    CareerAdviceService,
    Depends(get_career_advice_service),
]


@lru_cache
def get_cover_letter_drafter() -> CoverLetterDrafter:
    return CoverLetterDrafter(
        llm=get_chat_model(),
        settings=get_settings(),
    )


@lru_cache
def get_cover_letter_service() -> CoverLetterService:
    return CoverLetterService(
        agent=get_cover_letter_drafter(),
    )


def get_cv_extractor(llm: BaseChatModel = Depends(get_chat_model)) -> CVExtractor:
    return CVExtractor(llm=llm, settings=get_settings())


def get_cv_ingestion_service(
    storage_service: StorageService = Depends(get_storage_service),
    pdf_inspector: PdfInspector = Depends(get_pdf_inspector),
    text_extractor: NativePdfTextExtractor = Depends(get_native_pdf_text_extractor),
    ocr_extractor: PdfOcrExtractor = Depends(get_pdf_ocr_extractor),
    text_merger: PdfTextMerger = Depends(get_pdf_text_merger),
) -> CVIngestionService:
    return CVIngestionService(
        storage=storage_service,
        pdf_inspector=pdf_inspector,
        text_extractor=text_extractor,
        ocr_extractor=ocr_extractor,
        text_merger=text_merger,
    )


def get_cv_processing_service(
    ingestion_service: CVIngestionService = Depends(get_cv_ingestion_service),
    parser_agent: CVExtractor = Depends(get_cv_extractor),
    storage_service: StorageService = Depends(get_storage_service),
    cv_repository: CVRepository = Depends(get_cv_repository),
) -> CVProcessingService:
    return CVProcessingService(
        ingestion_service=ingestion_service,
        parser_agent=parser_agent,
        storage_service=storage_service,
        cv_repository=cv_repository,
    )


CVIngestionServiceDependency = Annotated[
    CVIngestionService,
    Depends(get_cv_ingestion_service),
]

CVProcessingServiceDependency = Annotated[
    CVProcessingService,
    Depends(get_cv_processing_service),
]

ChatModelDependency = Annotated[BaseChatModel, Depends(get_chat_model)]

# Job Search dependencies


@lru_cache
def get_job_database_engine() -> AsyncEngine:
    return create_job_database_engine(get_settings())


@lru_cache
def get_job_session_factory() -> JobSessionFactory:
    return create_job_session_factory(get_job_database_engine())


@lru_cache
def get_job_search_repository() -> PostgresJobSearchRepository:
    return PostgresJobSearchRepository(get_job_session_factory())


@lru_cache
def get_market_insights() -> MarketInsights:
    return MarketInsights(PostgresMarketStats(get_job_session_factory()))


@lru_cache
def get_job_embeddings() -> Embeddings:
    return EmbeddingFactory.create(get_settings())


def warm_up_job_embeddings() -> None:
    """Load the embedding model ahead of the first job search.

    The load runs in a daemon thread: it must delay neither start-up nor a
    reload, and a failure only means the first search loads the model itself.
    """
    # Resolved here, before any request, so the thread and the vector index
    # share one cached instance (lru_cache does not dedupe concurrent misses).
    loader = getattr(get_job_embeddings(), "load", None)

    if loader is None:
        return

    def load() -> None:
        try:
            loader()
            logger.info("Job embedding model warmed up")
        except Exception:
            logger.exception("Job embedding model warm-up failed")

    threading.Thread(target=load, name="job-embedding-warmup", daemon=True).start()


@lru_cache
def get_job_qdrant_client() -> AsyncQdrantClient:
    return create_qdrant_client(get_settings())


@lru_cache
def get_job_vector_index() -> QdrantJobVectorIndex:
    return QdrantJobVectorIndex(
        client=get_job_qdrant_client(),
        embeddings=get_job_embeddings(),
        settings=get_settings(),
    )


@lru_cache
def get_job_search_query_analyzer() -> JobSearchQueryAnalyzer:
    return JobSearchQueryAnalyzer(
        llm=get_chat_model(),
        settings=get_settings(),
    )


@lru_cache
def get_job_search_service() -> HybridJobSearchService:
    return HybridJobSearchService(
        query_analyzer=get_job_search_query_analyzer(),
        repository=get_job_search_repository(),
        vector_index=get_job_vector_index(),
        candidate_limit=100,
    )


JobSearchServiceDependency = Annotated[
    HybridJobSearchService,
    Depends(get_job_search_service),
]


@lru_cache
def get_job_search_agent() -> JobSearchAgent | None:
    """The agentic search loop for chat workflows; None when disabled.

    The REST /jobs/search endpoint keeps using the deterministic service, so
    its pagination stays stable.
    """
    settings = get_settings()
    if not settings.job_search_agent_enabled:
        return None

    return JobSearchAgent(
        llm=get_chat_model(),
        search_service=get_job_search_service(),
        max_searches=settings.job_search_agent_max_searches,
    )


async def close_job_search_resources() -> None:
    if get_recommendation_run_service.cache_info().currsize:
        await get_recommendation_run_service().close()
    get_recommendation_run_service.cache_clear()
    get_recommendation_graph.cache_clear()
    get_recommendation_run_repository.cache_clear()

    if get_job_qdrant_client.cache_info().currsize:
        await get_job_qdrant_client().close()

    if get_job_database_engine.cache_info().currsize:
        await get_job_database_engine().dispose()

    get_cv_analysis_service.cache_clear()
    get_cv_quality_assessor.cache_clear()

    get_career_advice_service.cache_clear()
    get_career_plan_writer.cache_clear()

    get_cover_letter_service.cache_clear()
    get_cover_letter_drafter.cache_clear()

    get_job_search_agent.cache_clear()
    get_job_search_service.cache_clear()
    get_job_search_query_analyzer.cache_clear()

    get_job_matching_service.cache_clear()
    get_match_scorer.cache_clear()

    get_job_vector_index.cache_clear()
    get_job_qdrant_client.cache_clear()
    get_job_embeddings.cache_clear()
    get_job_search_repository.cache_clear()
    get_market_insights.cache_clear()

    get_job_session_factory.cache_clear()
    get_job_database_engine.cache_clear()


@lru_cache
def get_match_scorer() -> JobMatchScorer:
    return JobMatchScorer(
        llm=get_chat_model(),
        settings=get_settings(),
    )


@lru_cache
def get_job_matching_service() -> JobMatchingService:
    settings = get_settings()
    return JobMatchingService(
        agent=get_match_scorer(),
        model_version=settings.llm_model,
        cache_size=settings.job_matching_cache_size,
    )


JobMatchingServiceDependency = Annotated[
    JobMatchingService,
    Depends(get_job_matching_service),
]


# --------------------------------------------------------------------------
# Job assistant workflow (Orchestrator + agents)
# --------------------------------------------------------------------------
@lru_cache
def get_recommendation_run_repository() -> RecommendationRunRepository:
    return LocalJsonRecommendationRunRepository(get_settings())


def get_stored_cv_reparser() -> StoredCVReparser:
    storage = get_storage_service()
    processing = get_cv_processing_service(
        ingestion_service=get_cv_ingestion_service(
            storage_service=storage,
            pdf_inspector=get_pdf_inspector(),
            text_extractor=get_native_pdf_text_extractor(),
            ocr_extractor=get_pdf_ocr_extractor(),
            text_merger=get_pdf_text_merger(),
        ),
        parser_agent=get_cv_extractor(llm=get_chat_model()),
        storage_service=storage,
        cv_repository=get_cv_repository(),
    )
    return StoredCVReparser(storage=storage, processing=processing)


@lru_cache
def get_recommendation_graph() -> CompiledStateGraph:
    settings = get_settings()
    llm = get_chat_model()
    timeout = settings.llm_timeout_seconds
    cv_agent = CVAgent(
        cv_repository=get_cv_repository(),
        profiler=CandidateProfiler(
            llm=llm,
            structured_output_method=settings.llm_structured_output_method,
            timeout_seconds=timeout,
        ),
        llm=llm,
        analyzer=get_cv_analysis_service(),
        reparser=get_stored_cv_reparser(),
        timeout_seconds=timeout,
        max_query_steps=settings.agent_max_steps,
    )
    nodes = RecommendationNodes(
        cv_agent=cv_agent,
        job_search_service=get_job_search_service(),
        job_search_agent=get_job_search_agent(),
        matching_agent=MatchingAgent(
            scorer=get_job_matching_service(),
            llm=llm,
            low_fit_threshold=settings.matching_low_fit_threshold,
            max_verifications=settings.agent_max_cv_questions,
            max_steps=settings.agent_max_steps,
            scoring_timeout_seconds=settings.job_matching_workflow_timeout_seconds,
            decision_timeout_seconds=timeout,
        ),
        career_advisor=CareerAdvisorAgent(
            planner=get_career_advice_service(),
            llm=llm,
            market=get_market_insights(),
            # Demand, three market tools and the plan.
            max_steps=settings.agent_max_steps + 2,
            timeout_seconds=timeout,
        ),
        cover_letter_writer=CoverLetterWriterAgent(
            drafter=get_cover_letter_service(),
            llm=llm,
            max_questions=settings.agent_max_cv_questions,
            max_steps=settings.agent_max_steps,
            timeout_seconds=timeout,
        ),
        reviewer=ReviewerAgent(
            llm=llm,
            mode=settings.recommendation_reviewer_mode,
            timeout_seconds=timeout,
            max_steps=settings.reviewer_max_steps,
        ),
        composer=AnswerComposer(
            llm=llm,
            structured_output_method=settings.llm_structured_output_method,
            timeout_seconds=max(timeout, 90.0),
            max_jobs=settings.recommendation_max_matches,
        ),
        orchestrator=OrchestratorAgent(
            llm=llm,
            structured_output_method=settings.llm_structured_output_method,
            timeout_seconds=timeout,
            max_steps=settings.orchestrator_max_steps,
            mode=settings.orchestrator_mode,
            max_peer_requests=settings.agent_max_peer_requests,
            max_retries=settings.agent_max_retries,
        ),
        max_matches=settings.recommendation_max_matches,
        min_usable_jds=settings.recommendation_min_usable_jds,
        max_revisions=settings.recommendation_max_revisions,
        search_page_size=settings.recommendation_search_page_size,
    )
    return build_recommendation_graph(nodes)


@lru_cache
def get_recommendation_run_service() -> RecommendationRunService:
    return RecommendationRunService(
        graph=get_recommendation_graph(),
        repository=get_recommendation_run_repository(),
        timeout_seconds=get_settings().recommendation_run_timeout_seconds,
    )

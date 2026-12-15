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
    CareerAdviceAgent,
    CoverLetterAgent,
    CVAnalysisAgent,
    CVParserAgent,
    JobMatchingAgent,
    JobSearchAgent,
)
from app.agents.candidate_profiler_agent import CandidateProfilerAgent
from app.agents.final_recommendation_agent import FinalRecommendationAgent
from app.agents.job_matching_agent import JobMatchReviewer
from app.agents.orchestrator_agent import OrchestratorAgent
from app.agents.reviewer_agent import ReviewerAgent
from app.agents.supervisor_agent import SupervisorAgent
from app.core.config import get_settings
from app.database import (
    JobSessionFactory,
    create_job_database_engine,
    create_job_session_factory,
)
from app.embeddings import EmbeddingFactory
from app.graphs.conversation import ConversationNodes, build_conversation_graph
from app.graphs.recommendation import RecommendationNodes, build_recommendation_graph
from app.llm import LLMFactory
from app.memory import ConversationMemory
from app.repositories.cv import CVRepository, LocalJsonCVRepository
from app.repositories.postgres_job_search import PostgresJobSearchRepository
from app.repositories.recommendation_run import (
    LocalJsonRecommendationRunRepository,
    RecommendationRunRepository,
)
from app.services.career_advice import CareerAdviceService
from app.services.conversation import ConversationIntentAnalyzer, ConversationService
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
def get_cv_analysis_agent() -> CVAnalysisAgent:
    return CVAnalysisAgent(llm=get_chat_model(), settings=get_settings())


@lru_cache
def get_cv_analysis_service() -> CVAnalysisService:
    return CVAnalysisService(agent=get_cv_analysis_agent())


CVAnalysisServiceDependency = Annotated[
    CVAnalysisService,
    Depends(get_cv_analysis_service),
]


@lru_cache
def get_career_advice_agent() -> CareerAdviceAgent:
    return CareerAdviceAgent(
        llm=get_chat_model(),
        settings=get_settings(),
    )


@lru_cache
def get_career_advice_service() -> CareerAdviceService:
    return CareerAdviceService(
        agent=get_career_advice_agent(),
    )


CareerAdviceServiceDependency = Annotated[
    CareerAdviceService,
    Depends(get_career_advice_service),
]


@lru_cache
def get_cover_letter_agent() -> CoverLetterAgent:
    return CoverLetterAgent(
        llm=get_chat_model(),
        settings=get_settings(),
    )


@lru_cache
def get_cover_letter_service() -> CoverLetterService:
    return CoverLetterService(
        agent=get_cover_letter_agent(),
    )


def get_cv_parser_agent(llm: BaseChatModel = Depends(get_chat_model)) -> CVParserAgent:
    return CVParserAgent(llm=llm, settings=get_settings())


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
    parser_agent: CVParserAgent = Depends(get_cv_parser_agent),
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

    get_conversation_graph.cache_clear()

    if get_conversation_memory.cache_info().currsize:
        await get_conversation_memory().close()

    get_conversation_memory.cache_clear()

    if get_job_qdrant_client.cache_info().currsize:
        await get_job_qdrant_client().close()

    if get_job_database_engine.cache_info().currsize:
        await get_job_database_engine().dispose()

    get_cv_analysis_service.cache_clear()
    get_cv_analysis_agent.cache_clear()

    get_career_advice_service.cache_clear()
    get_career_advice_agent.cache_clear()

    get_cover_letter_service.cache_clear()
    get_cover_letter_agent.cache_clear()

    get_job_search_agent.cache_clear()
    get_supervisor_agent.cache_clear()
    get_job_search_service.cache_clear()
    get_job_search_query_analyzer.cache_clear()

    get_job_matching_service.cache_clear()
    get_job_matching_agent.cache_clear()

    get_job_vector_index.cache_clear()
    get_job_qdrant_client.cache_clear()
    get_job_embeddings.cache_clear()
    get_job_search_repository.cache_clear()

    get_job_session_factory.cache_clear()
    get_job_database_engine.cache_clear()


@lru_cache
def get_job_matching_agent() -> JobMatchingAgent:
    return JobMatchingAgent(
        llm=get_chat_model(),
        settings=get_settings(),
    )


@lru_cache
def get_job_matching_service() -> JobMatchingService:
    settings = get_settings()
    return JobMatchingService(
        agent=get_job_matching_agent(),
        model_version=settings.llm_model,
        cache_size=settings.job_matching_cache_size,
    )


JobMatchingServiceDependency = Annotated[
    JobMatchingService,
    Depends(get_job_matching_service),
]


@lru_cache
def get_conversation_memory() -> ConversationMemory:
    return ConversationMemory(get_settings())


async def start_conversation_memory_resources() -> None:
    await get_conversation_memory().start()


@lru_cache
def get_supervisor_agent() -> SupervisorAgent:
    settings = get_settings()
    return SupervisorAgent(
        llm=get_chat_model(),
        mode=settings.multi_agent_supervisor_mode,
        max_handoffs=settings.multi_agent_max_handoffs,
        max_feedback_rounds=settings.multi_agent_max_feedback_rounds,
    )


@lru_cache
def get_conversation_graph() -> CompiledStateGraph:
    settings = get_settings()
    analyzer = ConversationIntentAnalyzer(llm=get_chat_model(), settings=get_settings())
    nodes = ConversationNodes(
        analyzer=analyzer,
        cv_repository=get_cv_repository(),
        cv_analysis_service=get_cv_analysis_service(),
        career_advice_service=get_career_advice_service(),
        cover_letter_service=get_cover_letter_service(),
        job_search_service=get_job_search_service(),
        job_matching_service=get_job_matching_service(),
        workflow_matching_timeout_seconds=(
            get_settings().job_matching_workflow_timeout_seconds
        ),
        job_search_agent=get_job_search_agent(),
        supervisor=get_supervisor_agent(),
        match_reviewer=JobMatchReviewer(
            llm=get_chat_model(),
            timeout_seconds=settings.job_matching_request_timeout_seconds,
        ),
        feedback_enabled=settings.multi_agent_feedback_enabled,
        low_fit_threshold=settings.multi_agent_low_fit_threshold,
        max_feedback_rounds=settings.multi_agent_max_feedback_rounds,
        cover_letter_revision_enabled=settings.multi_agent_cover_letter_revision,
    )

    return build_conversation_graph(
        nodes, checkpointer=get_conversation_memory().checkpointer
    )


ConversationGraphDependency = Annotated[
    CompiledStateGraph, Depends(get_conversation_graph)
]


def get_conversation_service(graph: ConversationGraphDependency) -> ConversationService:
    return ConversationService(graph=graph)


ConversationServiceDependency = Annotated[
    ConversationService, Depends(get_conversation_service)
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
        parser_agent=get_cv_parser_agent(llm=get_chat_model()),
        storage_service=storage,
        cv_repository=get_cv_repository(),
    )
    return StoredCVReparser(storage=storage, processing=processing)


@lru_cache
def get_recommendation_graph() -> CompiledStateGraph:
    settings = get_settings()
    llm = get_chat_model()
    nodes = RecommendationNodes(
        cv_repository=get_cv_repository(),
        cv_reparser=get_stored_cv_reparser(),
        profiler=CandidateProfilerAgent(
            llm=llm,
            structured_output_method=settings.llm_structured_output_method,
            timeout_seconds=settings.llm_timeout_seconds,
        ),
        job_search_service=get_job_search_service(),
        job_search_agent=get_job_search_agent(),
        matching_service=get_job_matching_service(),
        reviewer=ReviewerAgent(
            llm=llm,
            mode=settings.recommendation_reviewer_mode,
            timeout_seconds=settings.llm_timeout_seconds,
        ),
        final_agent=FinalRecommendationAgent(
            llm=llm,
            structured_output_method=settings.llm_structured_output_method,
            timeout_seconds=max(settings.llm_timeout_seconds, 90.0),
            max_jobs=settings.recommendation_max_matches,
        ),
        orchestrator=OrchestratorAgent(
            llm=llm,
            structured_output_method=settings.llm_structured_output_method,
            timeout_seconds=settings.llm_timeout_seconds,
        ),
        cv_analyzer=get_cv_analysis_service(),
        career_advisor=get_career_advice_service(),
        cover_letter_writer=get_cover_letter_service(),
        max_matches=settings.recommendation_max_matches,
        min_usable_jds=settings.recommendation_min_usable_jds,
        max_revisions=settings.recommendation_max_revisions,
        search_page_size=settings.recommendation_search_page_size,
        matching_timeout_seconds=settings.job_matching_workflow_timeout_seconds,
    )
    return build_recommendation_graph(nodes)


@lru_cache
def get_recommendation_run_service() -> RecommendationRunService:
    return RecommendationRunService(
        graph=get_recommendation_graph(),
        repository=get_recommendation_run_repository(),
        timeout_seconds=get_settings().recommendation_run_timeout_seconds,
    )

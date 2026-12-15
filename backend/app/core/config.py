from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# CORS origins
DEFAULT_CORS_ORIGINS = [
    "http://localhost:3000",
    "http://localhost:5173",
    "http://localhost:5500",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:5500",
]


class Settings(BaseSettings):
    # Application
    app_name: str = "Multi-Agent Job Assistant"
    app_version: str = "0.1.0"
    environment: Literal["development", "testing", "production"] = "development"
    debug: bool = Field(default=False, validation_alias="APP_DEBUG")
    api_prefix: str = Field(
        default="/api/v1",
        validation_alias="API_V1_PREFIX",
    )

    # Logging
    log_level: Literal[
        "DEBUG",
        "INFO",
        "WARNING",
        "ERROR",
        "CRITICAL",
    ] = "INFO"
    log_format: Literal["console", "json"] = "console"

    # CORS
    backend_cors_origins: list[str] = Field(
        default_factory=lambda: DEFAULT_CORS_ORIGINS.copy(),
    )
    backend_cors_allow_credentials: bool = True

    # Abuse protection (in-process limits; also enforce at the reverse proxy
    # when the API runs with more than one process).
    job_search_rate_limit_per_minute: int = Field(default=20, ge=1, le=1000)
    auth_login_max_failures_per_email: int = Field(default=5, ge=1, le=100)
    auth_login_max_failures_per_ip: int = Field(default=20, ge=1, le=1000)
    auth_login_failure_window_seconds: int = Field(default=900, ge=10, le=86_400)
    auth_register_rate_limit_per_hour: int = Field(default=10, ge=1, le=1000)

    # LLM
    llm_provider: Literal["openai", "9router"] = "openai"
    llm_model: str = "gpt-5-mini"
    llm_timeout_seconds: float = Field(default=60.0, gt=0)
    llm_max_retries: int = Field(default=2, ge=0, le=5)
    llm_structured_output_method: Literal[
        "json_schema",
        "function_calling",
    ] = "function_calling"
    job_matching_max_concurrency: int = Field(default=4, ge=1, le=32)
    job_matching_request_timeout_seconds: float = Field(default=75.0, gt=0, le=600)
    job_matching_workflow_timeout_seconds: float = Field(default=180.0, gt=0, le=900)
    job_matching_cache_size: int = Field(default=256, ge=0, le=10_000)
    # Agentic job search: the LLM reviews the results and may search again.
    job_search_agent_enabled: bool = True
    job_search_agent_max_searches: int = Field(default=3, ge=1, le=5)

    # Job assistant workflow: Orchestrator, worker agents and a Reviewer that
    # can send work back (at most max_revisions per agent).
    # orchestrator_mode llm: an LLM decides at choice points (an agent's
    # request, a failure); rules: the plan and the rules always decide.
    orchestrator_mode: Literal["llm", "rules"] = "llm"
    orchestrator_max_steps: int = Field(default=30, ge=6, le=60)
    # Requests between agents the Orchestrator may honour (per pair), and
    # retries of a failed agent.
    agent_max_peer_requests: int = Field(default=1, ge=0, le=3)
    agent_max_retries: int = Field(default=1, ge=0, le=3)
    # Step budgets of the agents' observe -> decide -> act loops.
    agent_max_steps: int = Field(default=4, ge=2, le=8)
    # Questions an agent may ask the CV Agent in one turn.
    agent_max_cv_questions: int = Field(default=2, ge=0, le=5)
    # Below this best score the Matching Agent may ask for a new search.
    matching_low_fit_threshold: float = Field(default=60.0, ge=0.0, le=100.0)

    recommendation_max_matches: int = Field(default=5, ge=1, le=10)
    recommendation_min_usable_jds: int = Field(default=3, ge=1, le=10)
    recommendation_max_revisions: int = Field(default=1, ge=0, le=3)
    recommendation_search_page_size: int = Field(default=10, ge=1, le=50)
    recommendation_reviewer_mode: Literal["llm_always", "llm_on_issue", "rules"] = (
        "llm_always"
    )
    # The Reviewer's loop: looks (inspect a match or a job, check the request
    # fit, read the letter, ask the CV Agent) plus the decision.
    reviewer_max_steps: int = Field(default=4, ge=1, le=8)
    recommendation_run_timeout_seconds: float = Field(default=900.0, gt=0, le=3600)

    openai_api_key: str | None = Field(default=None, repr=False)
    openai_base_url: str | None = Field(default=None, repr=False)

    nine_router_api_key: str | None = Field(default=None, repr=False)
    nine_router_base_url: str | None = Field(default=None, repr=False)

    max_cv_text_chars: int = Field(default=100_000, ge=1_000, le=500_000)
    cv_retention_days: int = Field(
        default=90,
        ge=1,
        le=3650,
        description="Days to retain an uploaded CV before it is purge-eligible.",
    )

    # LangSmith
    langsmith_tracing: bool = False
    langsmith_api_key: str | None = Field(default=None, repr=False)
    langsmith_project: str = "multi-agent-job-assistant"

    # Job storage
    job_storage_backend: Literal["jsonl", "postgres"] = "jsonl"
    job_database_url: str | None = Field(default=None, repr=False)
    job_database_pool_size: int = Field(default=5, ge=1, le=50)
    job_database_max_overflow: int = Field(default=10, ge=0, le=100)
    job_database_echo: bool = False

    # File upload
    max_upload_size_mb: int = 10
    max_cv_images: int = Field(default=5, ge=1, le=20)
    max_cv_total_upload_size_mb: int = Field(default=50, ge=1, le=200)
    allowed_cv_content_types: tuple[str, ...] = (
        "application/pdf",
        "image/jpeg",
        "image/png",
    )
    storage_dir: Path = Path("storage")
    upload_dir: Path = Path("storage/uploads")
    upload_chunk_size_bytes: int = Field(default=1024 * 1024, gt=0)
    max_pdf_pages: int = Field(default=20, ge=1, le=100)
    min_native_text_chars_per_page: int = Field(default=50, ge=0, le=1000)

    # OCR
    ocr_dpi: int = Field(default=180, ge=150, le=400)
    ocr_min_confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    ocr_text_det_limit_side_len: int = Field(default=1920, ge=960, le=4096)
    ocr_text_recognition_batch_size: int = Field(default=8, ge=1, le=32)

    # Durable CV processing worker
    cv_worker_poll_seconds: float = Field(default=1.0, gt=0.0, le=60.0)
    cv_task_lease_seconds: int = Field(default=120, ge=60, le=7200)
    cv_task_heartbeat_seconds: int = Field(default=30, ge=5, le=300)
    cv_task_timeout_seconds: int = Field(default=120, ge=30, le=1800)
    # OCR runs on CPU at ~17-36 s per page (BUG-028), so the processing budget
    # grows with the page count: timeout + pages * per_page, capped below.
    cv_task_timeout_seconds_per_page: int = Field(default=45, ge=0, le=600)
    cv_task_max_timeout_seconds: int = Field(default=1800, ge=60, le=7200)
    cv_task_max_attempts: int = Field(default=2, ge=1, le=10)

    # Pydantic settings
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Job embeddings
    embedding_model: str = "BAAI/bge-m3"
    embedding_model_version: str = Field(
        default="bge-m3-v1",
        min_length=1,
        max_length=100,
    )
    embedding_dimensions: int = Field(default=1024, ge=1024, le=1024)
    embedding_device: Literal["cpu", "cuda"] = "cpu"
    embedding_batch_size: int = Field(default=4, ge=1, le=32)
    embedding_max_length: int = Field(default=2048, ge=128, le=8192)
    embedding_cache_dir: Path = Path("storage/models")
    job_embedding_max_chars: int = Field(default=12_000, ge=1_000, le=50_000)
    # v2: canonical skills (skill taxonomy) + "Categories:" line.
    job_embedding_text_version: str = Field(
        default="v2",
        min_length=1,
        max_length=100,
    )
    # BGE-M3 sparse (lexical) head; when disabled only dense vectors are written.
    embedding_sparse_enabled: bool = True

    # Qdrant
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: str | None = Field(default=None, repr=False)
    qdrant_collection_name: str = "jobs_bge_m3_v3"
    qdrant_timeout_seconds: int = Field(default=30, gt=0)

    # Dense + sparse fusion for semantic job retrieval (app/vectorstores/fusion.py)
    vector_fusion_mode: Literal["dense", "sparse", "linear", "rrf"] = "linear"
    vector_fusion_dense_weight: float = Field(default=0.7, ge=0.0, le=1.0)

    # Upload size conversion
    @property
    def max_upload_size_bytes(self) -> int:
        return self.max_upload_size_mb * 1024 * 1024

    @property
    def max_cv_total_upload_size_bytes(self) -> int:
        return self.max_cv_total_upload_size_mb * 1024 * 1024

    # CORS validation
    @field_validator("backend_cors_origins")
    @classmethod
    def validate_cors_origins(cls, origins: list[str]) -> list[str]:
        normalized_origins: list[str] = []

        for origin in origins:
            normalized_origin = origin.rstrip("/")
            parsed_origin = urlsplit(normalized_origin)

            is_invalid = (
                normalized_origin == "*"
                or parsed_origin.scheme not in {"http", "https"}
                or not parsed_origin.netloc
                or bool(parsed_origin.path)
                or bool(parsed_origin.query)
                or bool(parsed_origin.fragment)
            )

            if is_invalid:
                raise ValueError(f"Invalid CORS origin: {origin}")

            normalized_origins.append(normalized_origin)

        return list(dict.fromkeys(normalized_origins))


# Cached settings
@lru_cache
def get_settings() -> Settings:
    return Settings()

"""How reliable a batch of job matches was (used by the career plan writer
to calibrate its confidence)."""

from enum import StrEnum

from pydantic import BaseModel, Field, model_validator


class WorkflowExecutionStatus(StrEnum):
    SUCCESS = "success"
    PARTIAL_SUCCESS = "partial_success"
    FAILED = "failed"
    # Nothing to match (e.g. the search returned no job): not an error.
    NO_RESULTS = "no_results"


class MatchingExecutionSummary(BaseModel):
    status: WorkflowExecutionStatus
    total: int = Field(ge=0)
    succeeded: int = Field(ge=0)
    failed: int = Field(ge=0)
    skipped: int = Field(ge=0)

    @property
    def reliability_ratio(self) -> float:
        return self.succeeded / self.total if self.total else 0.0

    @model_validator(mode="after")
    def validate_counts(self) -> "MatchingExecutionSummary":
        if self.succeeded + self.failed + self.skipped != self.total:
            raise ValueError("Matching execution counts must equal total.")
        if self.status == WorkflowExecutionStatus.SUCCESS:
            if self.total == 0 or self.succeeded != self.total:
                raise ValueError("Success requires every job to succeed.")
        if self.status == WorkflowExecutionStatus.PARTIAL_SUCCESS:
            if not 0 < self.succeeded < self.total:
                raise ValueError("Partial success requires mixed outcomes.")
        if self.status == WorkflowExecutionStatus.FAILED and self.succeeded:
            raise ValueError("Failed execution cannot contain successes.")
        if self.status == WorkflowExecutionStatus.NO_RESULTS and self.total:
            raise ValueError("no_results requires an empty candidate list.")
        return self

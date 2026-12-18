from uuid import UUID

from pydantic import BaseModel, Field


class CVDeletionData(BaseModel):
    deleted: bool = True
    purged_conversation_ids: list[UUID] = Field(default_factory=list)

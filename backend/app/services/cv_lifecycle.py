from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Protocol
from uuid import UUID

if TYPE_CHECKING:
    from app.repositories.cv import CVRepository
    from app.repositories.ownership import OwnershipRepository
    from app.services.storage import StorageService


class RunsForCV(Protocol):
    async def delete_for_cv(self, *, user_id: UUID, cv_id: str) -> list[UUID]: ...


class CVDataLifecycleService:
    """Coordinate deletion of a CV and data derived from it."""

    def __init__(
        self,
        *,
        user_id: UUID,
        ownership: OwnershipRepository,
        profiles: CVRepository,
        storage: StorageService,
        recommendation_runs: RunsForCV | None = None,
    ) -> None:
        self._user_id = user_id
        self._ownership = ownership
        self._profiles = profiles
        self._storage = storage
        self._recommendation_runs = recommendation_runs

    async def delete(self, cv_id: str) -> list[UUID]:
        """Delete the CV, its file and the assistant runs that used it;
        returns the conversations that lost runs."""
        await self._ownership.require_cv(
            cv_id=cv_id,
            user_id=self._user_id,
        )

        # Assistant runs hold data derived from this CV. They go first: if
        # this fails, the ownership record remains and the delete can be
        # retried instead of leaving inaccessible personal data behind.
        affected_threads: list[UUID] = []
        if self._recommendation_runs is not None:
            affected_threads = await self._recommendation_runs.delete_for_cv(
                user_id=self._user_id, cv_id=cv_id
            )

        cleanup_results = await asyncio.gather(
            self._profiles.delete(cv_id),
            self._storage.delete_by_id(cv_id),
            return_exceptions=True,
        )
        failures = [
            failure
            for failure in cleanup_results
            if isinstance(failure, BaseException)
        ]
        if failures:
            raise failures[0]

        await self._ownership.delete_cv(
            cv_id=cv_id,
            user_id=self._user_id,
        )
        return affected_threads

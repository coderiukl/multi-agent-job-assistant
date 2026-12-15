"""Persistence of assistant runs: one JSON file per user message."""

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Protocol
from uuid import UUID

import aiofiles
from pydantic import BaseModel, ValidationError

from app.core.config import Settings
from app.core.exceptions import StorageException
from app.schemas.recommendation import RecommendationRunData

logger = logging.getLogger(__name__)


class StoredRecommendationRun(BaseModel):
    user_id: UUID
    run: RecommendationRunData


class RecommendationRunRepository(Protocol):
    async def save(self, *, user_id: UUID, run: RecommendationRunData) -> None: ...

    async def get(self, run_id: UUID) -> StoredRecommendationRun | None: ...

    async def list_for_user(self, user_id: UUID) -> list[RecommendationRunData]: ...

    async def delete_for_cv(self, *, user_id: UUID, cv_id: str) -> None: ...

    async def delete_thread(self, *, user_id: UUID, thread_id: UUID) -> None: ...


class LocalJsonRecommendationRunRepository:
    def __init__(self, settings: Settings) -> None:
        self._directory = settings.upload_dir / "recommendations"
        self._directory.mkdir(parents=True, exist_ok=True)

    async def save(self, *, user_id: UUID, run: RecommendationRunData) -> None:
        path = self._path(run.run_id)
        temporary = path.with_suffix(".json.part")
        payload = StoredRecommendationRun(user_id=user_id, run=run).model_dump_json()
        try:
            async with aiofiles.open(temporary, mode="w", encoding="utf-8") as output:
                await output.write(payload)
            await asyncio.to_thread(os.replace, temporary, path)
        except OSError as exc:
            logger.exception(
                "Failed to persist recommendation run",
                extra={"run_id": str(run.run_id)},
            )
            raise StorageException(
                message="The recommendation run could not be stored."
            ) from exc
        finally:
            await asyncio.to_thread(temporary.unlink, missing_ok=True)

    async def get(self, run_id: UUID) -> StoredRecommendationRun | None:
        return await self._read(self._path(run_id))

    async def list_for_user(self, user_id: UUID) -> list[RecommendationRunData]:
        paths = await asyncio.to_thread(lambda: list(self._directory.glob("*.json")))
        runs: list[RecommendationRunData] = []
        for path in paths:
            stored = await self._read(path)
            if stored is not None and stored.user_id == user_id:
                runs.append(stored.run)
        runs.sort(key=lambda run: run.created_at, reverse=True)
        return runs

    async def delete_for_cv(self, *, user_id: UUID, cv_id: str) -> None:
        for run in await self.list_for_user(user_id):
            if run.cv_id == cv_id:
                await asyncio.to_thread(self._path(run.run_id).unlink, missing_ok=True)
        # Runs saved by an older version may no longer validate; they still
        # hold data from the CV and go with it.
        for path in await self._unreadable_for_user(user_id):
            if self._raw_field(path, "cv_id") == cv_id:
                await asyncio.to_thread(path.unlink, missing_ok=True)

    async def delete_thread(self, *, user_id: UUID, thread_id: UUID) -> None:
        for run in await self.list_for_user(user_id):
            if run.conversation_id == thread_id:
                await asyncio.to_thread(self._path(run.run_id).unlink, missing_ok=True)

    async def _unreadable_for_user(self, user_id: UUID) -> list[Path]:
        paths = await asyncio.to_thread(lambda: list(self._directory.glob("*.json")))
        found: list[Path] = []
        for path in paths:
            if await self._read(path, quiet=True) is not None:
                continue
            if self._raw_value(path, "user_id") == str(user_id):
                found.append(path)
        return found

    @staticmethod
    def _raw(path: Path) -> dict | None:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    @classmethod
    def _raw_value(cls, path: Path, key: str) -> str | None:
        value = (cls._raw(path) or {}).get(key)
        return str(value) if value is not None else None

    @classmethod
    def _raw_field(cls, path: Path, key: str) -> str | None:
        run = (cls._raw(path) or {}).get("run")
        value = run.get(key) if isinstance(run, dict) else None
        return str(value) if value is not None else None

    async def _read(
        self, path: Path, *, quiet: bool = False
    ) -> StoredRecommendationRun | None:
        try:
            async with aiofiles.open(path, encoding="utf-8") as source:
                payload = await source.read()
            return StoredRecommendationRun.model_validate_json(payload)
        except FileNotFoundError:
            return None
        except (OSError, ValidationError):
            if quiet:
                return None
            logger.warning(
                "Skipping an unreadable recommendation run",
                extra={"path": path.name},
                exc_info=True,
            )
            return None

    def _path(self, run_id: UUID) -> Path:
        return self._directory / f"{UUID(str(run_id))}.json"

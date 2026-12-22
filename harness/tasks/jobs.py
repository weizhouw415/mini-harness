"""Background polling loop that tracks detached tasks and triggers wakeups."""

from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)


class BackgroundTaskJobs:
    def __init__(self, service, *, poll_seconds: float = 2.0):
        self.service = service
        self.poll_seconds = poll_seconds
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="background-task-monitor")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await self.service.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Background task monitor iteration failed")
            await asyncio.sleep(self.poll_seconds)

"""Lifecycle-managed scheduler loop."""

import asyncio
import logging
from types import SimpleNamespace

from harness.scheduler.commands import execute

logger = logging.getLogger(__name__)


class ScheduleJobs:
    def __init__(self, service, *, poll_seconds=5):
        self.service, self.task, self.poll_seconds = service, None, poll_seconds

    def start(self):
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._loop(), name="schedules")

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    async def _loop(self):
        while True:
            try:
                for schedule_id in self.service.due():
                    try:
                        execute(self.service, SimpleNamespace(schedule_action="run", schedule_id=schedule_id), scheduled=True)
                    except Exception:
                        logger.exception("Could not trigger schedule %s", schedule_id)
            except Exception:
                logger.exception("Could not check scheduled tasks")
            await asyncio.sleep(self.poll_seconds)

"""Service server: FastAPI app; no parsing logic here.

Two processes in production: this app and the worker (tasks/executor), which it starts and keeps.
For tests the executor can be embedded (embed_executor) — the same code paths.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI

from letapis_extract.api.callers import OnlyPrograms
from letapis_extract.api.events import create_events_router
from letapis_extract.api.health import create_health_router
from letapis_extract.api.tasks import create_tasks_router
from letapis_extract.config import Settings
from letapis_extract.keeper import WorkerProcess
from letapis_extract.readers.registry import picture_of
from letapis_extract.spool import SpoolLayout
from letapis_extract.tasks.executor import Executor


def create_app(
    settings: Settings,
    spool: SpoolLayout,
    *,
    embed_executor: bool = False,
    reader_overrides: dict[str, object] | None = None,
    worker: WorkerProcess | None = None,
) -> FastAPI:
    # The API process never runs a task: it must not pay the readers'
    # warm-up. The embedded executor (tests, dev) does read — there it warms.
    executor = Executor(settings, spool, reader_overrides, warm_readers=embed_executor)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = None
        if embed_executor:
            task = asyncio.create_task(executor.run())
        elif worker is not None:
            task = asyncio.create_task(worker.keep())
        try:
            yield
        finally:
            if worker is not None:
                await worker.stop()
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    spool.ensure()
    spool.sweep("inbox")  # half an upload of a service that was ended
    own = picture_of(executor.roles)  # said only until the worker has spoken
    app = FastAPI(title="letapis-extract", lifespan=lifespan)
    app.state.settings = settings
    app.state.spool = spool
    app.add_middleware(OnlyPrograms, names=settings.server.names, host=settings.server.host)
    app.include_router(create_tasks_router(settings, spool, own))
    app.include_router(create_events_router(settings, spool))
    app.include_router(create_health_router(settings, spool, own, worker))
    return app
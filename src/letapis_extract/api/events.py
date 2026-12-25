"""Event channel: one WebSocket for all tasks plus missed after reconnect.

The engine opens the connection and subscribes, and only then asks for what it
missed from the mark of the last accepted event: an event that happens between
the two arrives through the channel, and duplicates are harmless — the result
pickup is idempotent. The socket is not closed when a task finishes: the channel
is one for all tasks, task_id travels inside the event.
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from letapis_extract.config import Settings
from letapis_extract.spool import SpoolLayout
from letapis_extract.tasks.models import TERMINAL_STATES


def create_events_router(settings: Settings, spool: SpoolLayout) -> APIRouter:
    router = APIRouter()

    @router.get("/v1/events/missed")
    def missed(after: int = 0, revisions: bool = False) -> list[dict]:
        events = spool.read_events(after_id=after, terminal_only=True)
        return [
            event.model_dump(mode="json", exclude_none=True)
            for event in events if event.revision or not revisions
        ]

    @router.websocket("/v1/events")
    async def events(websocket: WebSocket) -> None:
        await websocket.accept()
        offset = spool.log_size()

        async def send_new() -> None:
            nonlocal offset
            try:
                while True:
                    fresh, offset = spool.events_since(offset)
                    for event in fresh:
                        if event.state in TERMINAL_STATES:
                            await websocket.send_json(event.model_dump(mode="json", exclude_none=True))
                    await asyncio.sleep(settings.server.event_poll_s)
            except (WebSocketDisconnect, RuntimeError):  # the client left while being sent to
                return
            except OSError:  # no log, no channel: the engine connects again and asks what it missed
                await websocket.close(1011)

        sender = asyncio.create_task(send_new())
        try:
            # Heard at once, or a stop of the service waits for a client that has already gone.
            while (await websocket.receive())["type"] != "websocket.disconnect":
                pass
        finally:
            sender.cancel()

    return router
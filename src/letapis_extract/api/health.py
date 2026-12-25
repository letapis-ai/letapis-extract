"""Health: state is a fact — queue depth and worker heartbeat, not a timer.

The panel's lamp aggregates the worker: it goes out on the first poll with
state != ok, within unhealthy_after_s of the worker's loss.
"""

from __future__ import annotations

import json
from dataclasses import asdict, fields
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path

from fastapi import APIRouter

from letapis_extract.config import Settings
from letapis_extract.keeper import WorkerProcess
from letapis_extract.readers.registry import Picture
from letapis_extract.spool import SpoolLayout, read_state
from letapis_extract.tasks.models import TERMINAL_STATES


def health_state(
    heartbeat_age_s: float | None, queue_depth: int, unhealthy_after_s: float
) -> str:
    """ok | busy | unhealthy — unhealthy wins over busy (a dead worker matters more)."""
    if heartbeat_age_s is None or heartbeat_age_s >= unhealthy_after_s:
        return "unhealthy"
    if queue_depth > 0:
        return "busy"
    return "ok"


def queue_depth(spool: SpoolLayout) -> int:
    """Tasks awaiting a verdict; dead ones in processing/ are not the queue."""
    depth = 0
    for folder in ("inbox", "processing"):
        for spec_file in getattr(spool, folder).glob("*/spec.json"):
            if read_state(spec_file.parent) not in TERMINAL_STATES:
                depth += 1
    return depth


def _read_beat(spool: SpoolLayout) -> tuple[dict, float] | None:
    """(data, age_s) of the heartbeat file; None when it is absent or unreadable."""
    try:
        data = json.loads(spool.heartbeat_file.read_text(encoding="utf-8"))
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(data["ts"])).total_seconds()
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return data, age


def read_heartbeat(spool: SpoolLayout) -> tuple[int | None, float | None, dict]:
    """(pid, age_s, memory) from the worker's heartbeat file; (None, None, {}) when there is none."""
    beat = _read_beat(spool)
    if beat is None:
        return None, None, {}
    data, age = beat
    memory = {key: data[key] for key in ("rss_mb", "rss_peak_mb") if key in data}
    return data.get("pid"), max(age, 0.0), memory


def _said_of_pictures(spool: SpoolLayout, max_age_s: float) -> dict | None:
    beat = _read_beat(spool)
    said = beat[0].get("pictures") if beat is not None and beat[1] < max_age_s else None
    return said if isinstance(said, dict) else None


def _mark_of_the_beat(spool: SpoolLayout) -> object:
    beat = _read_beat(spool)
    return None if beat is None else beat[0].get("mark")


def worker_picture(spool: SpoolLayout) -> Picture | None:
    """The readers by the last word of the worker, however old: the files wait for it and not for another.

    None before the first word, and when it is of a program that did not yet name all of this.
    """
    beat = _read_beat(spool)
    said = [] if beat is None else [beat[0].get(field.name) for field in fields(Picture)]
    whole = said and all(
        isinstance(entries, list) and all(isinstance(entry, dict) and "extensions" in entry for entry in entries)
        for entries in said
    )
    return Picture(*said) if whole else None


def container_memory(cgroup_dir: Path = Path("/sys/fs/cgroup")) -> dict:
    """Memory of the whole container, the number its limit acts on; a key is absent when its file is."""
    memory = {}
    for key, name in (("memory_current_mb", "memory.current"), ("memory_peak_mb", "memory.peak")):
        try:
            memory[key] = round(int((cgroup_dir / name).read_text()) / (1024 * 1024), 1)
        except (OSError, ValueError):
            continue
    return memory


def health_payload(
    settings: Settings,
    spool: SpoolLayout,
    own: Picture = Picture([], [], []),
    worker: WorkerProcess | None = None,
) -> dict:
    pid, age, memory = read_heartbeat(spool)
    depth = queue_depth(spool)
    state = health_state(age, depth, settings.heartbeat.unhealthy_after_s)
    if worker is not None and _mark_of_the_beat(spool) != worker.mark:
        state = "unhealthy"  # the beat is of a worker that is gone; the new one has not beaten yet
    workers = []
    if pid is not None and age is not None:
        workers.append({"pid": pid, "heartbeat_age_s": round(age, 1), **memory})
    picture = worker_picture(spool)
    payload = {
        "state": state,
        "queue_depth": depth,
        "version": version("letapis-extract"),
        "workers": workers,
        **asdict(picture or own),
        **container_memory(),
    }
    if worker is not None:
        payload["worker_process"] = worker.state()
        if not payload["worker_process"]["running"]:
            payload["state"] = "unhealthy"
    shortage = spool.shortage(settings.limits.min_free_mb)
    if shortage:
        payload["disk_full"] = shortage
        payload["state"] = "unhealthy"
    # How many pictures wait for the strong model, and what holds them.
    pictures = _said_of_pictures(spool, settings.heartbeat.unhealthy_after_s)
    if pictures is not None:
        payload["pictures"] = pictures
    return payload


def create_health_router(
    settings: Settings,
    spool: SpoolLayout,
    own: Picture = Picture([], [], []),
    worker: WorkerProcess | None = None,
) -> APIRouter:
    router = APIRouter()

    @router.get("/health")
    def health() -> dict:
        return health_payload(settings, spool, own, worker)

    return router
"""A finished result leaves the outbox a week after it was last needed.

The service sees that a result was fetched and never that it was landed, so it counts the time and
not the fetches. Taken away too early it costs one more reading of the file, and no text.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import threading
import time
from collections.abc import Iterable
from pathlib import Path

import yaml

from letapis_extract.spool import SpoolLayout, current_since, stored_state
from letapis_extract.tasks.models import TaskState
from letapis_extract.tasks.revisions import TOO_SMALL, latest_result

log = logging.getLogger(__name__)

KEEPS_RESULTS_S = 7 * 24 * 3600.0
HOUR_S = 3600.0
#: A longer step of the clock is no wait: it was moved, or the machine slept, and the engine with it.
STEP_AT_MOST_S = 60.0
LOOKS_EVERY_S = 5.0


class Hour:
    """An hour lived through by the clock of the machine; a jump of the clock begins it anew."""

    def __init__(self, now: float, *, lasts_s: float = HOUR_S, step_at_most_s: float = STEP_AT_MOST_S) -> None:
        self._lasts_s, self._step_at_most_s = lasts_s, step_at_most_s
        self._since = self._last = now

    def is_over(self, now: float) -> bool:
        jumped = abs(now - self._last) > self._step_at_most_s
        self._last = now
        over = not jumped and now - self._since >= self._lasts_s
        if jumped or over:
            self._since = now
        return over


def _last_needed(directory: Path) -> float:
    """Finished or fetched (status.json), named to an engine (spec.json), or revised."""
    return max(place.stat().st_mtime for place in (
        directory / "status.json", directory / "spec.json", latest_result(directory)))


def _source_of(directory: Path) -> str | None:
    try:
        return json.loads((directory / "spec.json").read_text(encoding="utf-8"))["source_ref"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _has_pictures(directory: Path) -> bool:
    """Whether a model may be asked about a picture of the result: a small one is never sent."""
    result = latest_result(directory)
    if not any(result.glob("fig_*.png")):
        return False
    try:
        figures = yaml.safe_load((result / "meta.yaml").read_text(encoding="utf-8"))["figures"]
        return any(outcome != TOO_SMALL for outcome in figures.values())
    except (OSError, ValueError, yaml.YAMLError, KeyError, TypeError, AttributeError):
        return True  # it cannot be told: kept


def _last_with_pictures(spent: Iterable[Path], tasks: Iterable[Path]) -> set[Path]:
    """Those of `spent` a strong model may still be asked about: no later task of the file is there."""
    pictured = {directory for directory in spent if _has_pictures(directory)}
    if not pictured:
        return set()
    last: dict[str | Path, Path] = {}
    for directory in sorted(tasks, key=current_since):
        last[_source_of(directory) or directory] = directory  # a file nobody can name is its own
    return pictured & set(last.values())


def take_away(directory: Path, before: float) -> None:
    """Take away a result, unless somebody has needed it since it was judged."""
    scrap = directory.with_name(f".tmp-{directory.name}")
    try:
        if _last_needed(directory) >= before:
            return
        directory.rename(scrap)  # gone at once: nobody finds a half of it
    except OSError as exc:  # Windows, and an archive being packed from it: the next hour takes it
        log.warning("the result %s stays: %s", directory.name, exc)
        return
    shutil.rmtree(scrap, ignore_errors=True)


def forget_results(
    spool: SpoolLayout, before: float, *, keeps_pictures: bool, leaving: threading.Event | None = None
) -> None:
    """Take away the results last needed before that moment; `leaving` ends it between two of them."""
    tasks = [directory for directory in spool.outbox.iterdir() if not directory.name.startswith(".")]
    spent = []
    for directory in tasks:
        try:
            if stored_state(directory) == TaskState.DONE and _last_needed(directory) < before:
                spent.append(directory)
        except (OSError, ValueError, KeyError, TypeError):  # it says nothing to this program: kept
            continue
    kept = _last_with_pictures(spent, tasks) if keeps_pictures else set()
    for directory in spent:
        if leaving is not None and leaving.is_set():
            return
        if directory not in kept:
            take_away(directory, before)


async def forget_every_hour(
    spool: SpoolLayout, *, keeps_pictures: bool, hour_s: float = HOUR_S, step_s: float = LOOKS_EVERY_S
) -> None:
    hour = Hour(time.time(), lasts_s=hour_s)
    leaving = threading.Event()  # the loop waits for its threads before it ends, and beats no more by then
    try:
        while True:
            await asyncio.sleep(step_s)
            if not hour.is_over(time.time()):
                continue
            try:
                await asyncio.to_thread(
                    forget_results, spool, time.time() - KEEPS_RESULTS_S, keeps_pictures=keeps_pictures, leaving=leaving)
            except OSError as exc:
                log.warning("old results could not be removed: %s", exc)
    finally:
        leaving.set()

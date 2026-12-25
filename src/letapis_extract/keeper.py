"""The worker process beside serve: started, told its settings, watched and raised again by serve.

`Keeper` decides, from what one look saw and the time of that look; `WorkerProcess` looks and acts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from typing import BinaryIO

from letapis_extract.config import Settings
from letapis_extract.spool import SpoolLayout

log = logging.getLogger(__name__)

LOOK_EVERY_S = 1.0
#: A longer gap between two looks means that the machine slept or this process stood still.
SLEPT_S = 5 * LOOK_EVERY_S
#: Before the first beat: the readers are being loaded.
LOADS_WITHIN_S = 180.0
#: A worker that lived this long did come up: its end is not a fall.
STEADY_S = 60.0
LONGEST_PAUSE_S = 60.0
#: The panel kills everything 1.5 s after it asked to stop.
LEAVES_WITHIN_S = 1.0


def how_it_ended(code: int, last_words: str) -> str:
    """Why a process is gone. One ended by a signal said nothing of it: its last line is of something else."""
    if code < 0:
        return f"ended by {signal.Signals(-code).name}"
    how = "left by itself" if code == 0 else f"exit code {code}"
    return f"{how}: {last_words}" if last_words else how


class Keeper:
    """What to do about the worker: no processes and no clock here."""

    def __init__(self, beat_limit_s: float):
        self._beat_limit_s = beat_limit_s
        self._falls = 0
        self._last_exit: str | None = None
        self.started(0.0)

    def started(self, now: float) -> None:
        self._born = self._looked = self._beat_at = now
        self._beat: str | None = None
        self._start_at: float | None = None

    def look(self, now: float, *, gone: str | None, beat: str | None, beat_can_land: bool = True) -> str:
        """`start`, `kill` or `wait`; `gone` is why the process ended, None while it runs.
        On a full disk the beat cannot land, and its silence says nothing."""
        slept = now - self._looked > SLEPT_S
        self._looked = now
        if gone is not None:
            if self._start_at is None:
                self._last_exit = gone
                self._falls = 0 if now - self._born >= STEADY_S else self._falls + 1
                pause = min(2.0 ** (self._falls - 1), LONGEST_PAUSE_S) if self._falls else 0.0
                self._start_at = now + pause
            return "start" if now >= self._start_at else "wait"
        fresh = beat is not None and beat != self._beat
        if fresh:
            self._beat = beat
        if fresh or slept or not beat_can_land:
            self._beat_at = now
        limit = LOADS_WITHIN_S if self._beat is None else self._beat_limit_s
        return "kill" if now - self._beat_at > limit else "wait"

    def state(self, now: float) -> dict:
        """What /health says of the worker process."""
        state = {"running": self._start_at is None, "falls_in_a_row": self._falls}
        if self._last_exit is not None:
            state["last_exit"] = self._last_exit
        if self._start_at is not None:
            state["starts_in_s"] = round(max(self._start_at - now, 0.0), 1)
        return state


def ends_its_group(platform: str, pid: int, group: int | None) -> bool:
    """Whether a worker that leaves ends its process group: only one of its own, given by the keeper."""
    return platform != "win32" and group == pid


def end_group(leader: int, *, gently: bool = False) -> None:
    """End what the worker started, a hung converter say. Windows has no groups, and no converter."""
    if sys.platform != "win32":
        try:
            os.killpg(leader, signal.SIGTERM if gently else signal.SIGKILL)
        except (ProcessLookupError, PermissionError):  # nobody is left in it, or only the dead
            pass


class WorkerProcess:
    """The process itself. Its stdin is a leash: the worker leaves when the other end closes,
    so it never outlives serve, however serve ended. The first line of it tells the worker its
    mark and the settings of serve: the file may have been edited since."""

    def __init__(self, command: list[str], spool: SpoolLayout, settings: Settings,
                 leaving: Callable[[], bool], log: BinaryIO | None = None):
        self._command = command
        self._spool = spool
        self._settings = settings
        self._room_mb = max(settings.limits.min_free_mb, 1)
        self._leaving = leaving
        self._log = log if log is not None else sys.stderr.buffer
        self._keeper = Keeper(settings.heartbeat.unhealthy_after_s)
        #: In the beat of our worker; a process number repeats in a new container and is a launcher's on Windows.
        self.mark = ""
        self._not_started: str | None = None
        self._process: subprocess.Popen | None = None
        self._last_words = ""
        self._killed_for: str | None = None

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    def state(self) -> dict:
        state = self._keeper.state(time.monotonic())
        return state if self._process is not None else state | {"running": False}

    async def keep(self) -> None:
        self._start()
        while True:
            await asyncio.sleep(LOOK_EVERY_S)
            if self._leaving():
                await self.stop()  # now: serve still waits for an upload, and may be killed meanwhile
                return
            try:
                self._look_and_act()
            except Exception as exc:  # a look that failed must not leave the worker unwatched
                log.warning("the worker could not be looked after: %s", exc)

    def _look_and_act(self) -> None:
        step = self._keeper.look(
            time.monotonic(), gone=self._gone(), beat=self._beat(),
            beat_can_land=self._spool.shortage(self._room_mb) is None,
        )
        if step == "start":
            self._start()
        elif step == "kill":
            self._killed_for = "killed: it hung, its beat stopped"
            log.warning("worker %s %s", self.pid, self._killed_for)
            self._kill()

    async def stop(self) -> None:
        process = self._process
        if process is None:
            return
        process.stdin.close()
        try:
            await asyncio.to_thread(process.wait, LEAVES_WITHIN_S)
        except subprocess.TimeoutExpired:
            self._kill()
            await asyncio.to_thread(process.wait)
        end_group(process.pid)

    def _kill(self) -> None:
        end_group(self._process.pid)
        self._process.kill()

    def _start(self) -> None:
        """Start a worker; one that could not be started has fallen like any other."""
        former = self._process
        if former is not None or self._not_started:
            log.warning("worker starts again after: %s", self._gone())
        self._last_words, self._killed_for, self._not_started = "", None, None
        self._process, self.mark = None, uuid.uuid4().hex
        self._keeper.started(time.monotonic())
        process = None
        try:
            if former is not None:
                former.stdin.close()
                end_group(former.pid)
            process = subprocess.Popen(
                self._command, stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                process_group=None if sys.platform == "win32" else 0,
            )
            threading.Thread(target=self._pass_on, args=(process,), daemon=True).start()
        except Exception as exc:  # no such program, no process or no thread to be had: tried again
            if process is not None:
                process.kill()
                process.wait()
            self._not_started = f"not started: {type(exc).__name__}: {exc}"
            return
        self._process = process
        told = {"mark": self.mark, "settings": self._settings.model_dump()}
        try:
            process.stdin.write(json.dumps(told).encode() + b"\n")
            process.stdin.flush()
        except OSError:  # it is gone already, and the next look says why
            pass

    def _pass_on(self, process: subprocess.Popen) -> None:
        """The worker's stderr goes where ours goes; its last line is kept as the reason of its end."""
        for line in process.stderr:
            try:
                self._log.write(line)
                self._log.flush()
            except (OSError, ValueError):  # a full disk: the pipe is emptied all the same, or the worker stands
                pass
            if line.strip() and process is self._process:
                self._last_words = line.decode(errors="replace").strip()[:500]

    def _gone(self) -> str | None:
        if self._process is None:
            return self._not_started
        code = self._process.poll()
        if code is None:
            return None
        if self._killed_for:
            return self._killed_for
        return how_it_ended(code, self._last_words)

    def _beat(self) -> str | None:
        """The mark of the last beat of THIS process."""
        try:
            beat = json.loads(self._spool.heartbeat_file.read_text(encoding="utf-8"))
            return beat["ts"] if beat["mark"] == self.mark else None
        except (OSError, ValueError, KeyError, TypeError):
            return None

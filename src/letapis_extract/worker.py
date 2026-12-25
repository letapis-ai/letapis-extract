"""The worker process: it runs the executor and leaves at once when it is told to."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import threading
import time

from letapis_extract.config import Settings
from letapis_extract.keeper import LEAVES_WITHIN_S, end_group, ends_its_group
from letapis_extract.lock import Held, hold
from letapis_extract.spool import SpoolLayout
from letapis_extract.tasks.executor import Executor

#: The worker before this one may be on its way out.
WAITS_FOR_THE_FORMER_S = 15.0


def told_by_the_keeper() -> tuple[Settings, str]:
    """The settings of serve and the mark of this worker, the first line of the leash."""
    line = b""
    while not line.endswith(b"\n"):
        got = os.read(0, 1)  # not sys.stdin: its lock, held by the watch, aborts the interpreter's exit
        if not got:
            os._exit(0)
        line += got
    told = json.loads(line)
    return Settings.model_validate(told["settings"]), told["mark"]


def run_worker(settings: Settings, spool: SpoolLayout, *, mark: str) -> None:
    """It leaves when stdin closes, the way SIGTERM is left on."""
    working: tuple[asyncio.AbstractEventLoop, Executor] | None = None

    def end() -> None:
        try:
            group = None
            if sys.platform != "win32":
                group = os.getpgid(0)
            if ends_its_group(sys.platform, os.getpid(), group):
                try:
                    signal.signal(signal.SIGTERM, signal.SIG_IGN)
                except ValueError:  # from the watch of the leash, where the loop's handler outlives the signal
                    pass
                end_group(os.getpid(), gently=True)
        finally:
            os._exit(0)  # a reader's thread cannot be stopped, and it must not hold the exit

    def leave() -> None:
        try:
            if working is not None:
                working[1].hand_back()
        finally:
            end()

    def watch_the_leash() -> None:
        while os.read(0, 1024):
            pass
        if working is not None:
            try:
                working[0].call_soon_threadsafe(leave)
                time.sleep(LEAVES_WITHIN_S)  # a loop that hears nobody must not keep the process
            except RuntimeError:  # the loop is closed: the worker is leaving by itself
                pass
        end()

    threading.Thread(target=watch_the_leash, daemon=True).start()
    spool.ensure()
    try:
        held = hold(spool.worker_lock, WAITS_FOR_THE_FORMER_S)
    except Held as exc:
        raise SystemExit(f"the queue {spool.root} has a worker already, process {exc.process}") from exc
    executor = Executor(settings, spool, mark=mark)

    async def work() -> None:
        nonlocal working
        loop = asyncio.get_running_loop()
        working = (loop, executor)
        for number in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(number, leave)
            except NotImplementedError:  # Windows: there the leash is the only way to be asked
                break
        await executor.run()

    with held:
        asyncio.run(work())

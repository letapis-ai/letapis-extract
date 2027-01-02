"""Executor: takes tasks from the inbox, runs readers, writes results and events.

Runs as the worker process; the API process never parses. A task left in
processing/ after a crash becomes failed(crash) at startup, not silence.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import errno
import hashlib
import json
import logging
import math
import os
import queue
import shutil
import struct
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from letapis_extract.config import Settings
from letapis_extract.readers.base import Figure, ReaderReplaced, Refusal, ResultFolder, figure_text
from letapis_extract.readers.registry import (
    acting_reader,
    build_routing,
    build_with,
    discover_readers,
    picture_of,
    reader_roles,
    set_aside,
    wrong_names,
)
from letapis_extract.spool import SpoolLayout, atomic_publish, drop_source, read_state, stored_state
from letapis_extract.tasks.picture_pass import PicturePass
from letapis_extract.tasks.revisions import TOO_SMALL, meta_text
from letapis_extract.tasks.forgetting import forget_every_hour
from letapis_extract.tasks.models import (
    SCHEMA_VERSION,
    TERMINAL_STATES,
    TaskSpec,
    TaskState,
    TaskStatus,
)

log = logging.getLogger(__name__)

# So many threads lost to hung light readers stop the taking of new files, whatever else is read.
_MOST_HUNG = 4

# Refusal codes mapped to the contract's reason tokens.
REFUSAL_REASONS = {
    "unsupported_ext": "ext",
    "too_big": "too_big",
    "corrupt_input": "corrupt_input",
    "needs_runtime_unavailable": "needs_runtime_unavailable",
}


_RSS_BLIND_LOGGED = False


def current_rss_mb(status_path: Path = Path("/proc/self/status")) -> float:
    """Current process RSS: the status file on Linux, `ps` where there is none (macOS)."""
    global _RSS_BLIND_LOGGED
    try:
        for line in status_path.read_text(errors="replace").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024.0
    except (ValueError, IndexError, OSError):
        pass
    try:
        completed = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(os.getpid())],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
        )
        return int(completed.stdout.strip()) / 1024.0
    except (ValueError, subprocess.SubprocessError, OSError):
        if not _RSS_BLIND_LOGGED:
            _RSS_BLIND_LOGGED = True
            log.warning("rss is unmeasurable (no VmRSS in %s, no ps): the memory watchdog is blind", status_path)
        return 0.0


def peak_rss_mb(status_path: Path = Path("/proc/self/status")) -> float:
    """Peak RSS of this process: VmHWM on Linux, getrusage where there is no status file."""
    try:
        for line in status_path.read_text(errors="replace").splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1]) / 1024.0
    except (ValueError, IndexError, OSError):
        pass
    if sys.platform == "win32":  # it counts no peak: unmeasured, as current_rss_mb answers there
        return 0.0
    import resource

    # ru_maxrss is bytes on macOS and KiB on Linux.
    units_per_mb = 1024.0 * 1024.0 if sys.platform == "darwin" else 1024.0
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / units_per_mb


def _reason_of(directory: Path) -> str:
    return json.loads((directory / "status.json").read_text(encoding="utf-8")).get("reason") or "crash"


def should_stop(rss_mb: float, settings: Settings) -> bool:
    """Whether the worker should finish its batch and exit.

    One rss ceiling for every worker class: the model lives in its own
    server process, so no weights ride in the reader process and the ceiling no
    longer grows for heavy readers — the readers' resource class does not enter
    the answer. There is no model-memory peak to measure any more — the server
    keeps its own memory, and concurrent calls to it are limited by the heavy
    semaphore (one heavy task at a time).
    """
    return rss_mb > settings.worker.max_rss_mb


def _png_pixels(data: bytes) -> tuple[int, int] | None:
    """The PNG's width and height from its IHDR, or None when it is not a PNG.

    The figure contract is PNG; the IHDR width/height sit at bytes 16..24.
    """
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return struct.unpack(">II", data[16:24])


def _png_min_side(png: bytes) -> int | None:
    # A picture below the configured minimum side is an icon or a header logo —
    # not worth a model call.
    pixels = _png_pixels(png)
    return min(pixels) if pixels is not None else None


def _file_pixels(path: Path) -> tuple[int, int] | None:
    """PNG dimensions of a file on disk, or None (not a PNG, unreadable)."""
    try:
        with path.open("rb") as handle:
            return _png_pixels(handle.read(24))
    except OSError:
        return None


def _read_detail(target: str, size: int, pixels: tuple[int, int] | None) -> str:
    """What was read and how big it is — the record a hang is analysed from."""
    px = f", {pixels[0]}x{pixels[1]}" if pixels is not None else ""
    return f"{target} ({size} bytes{px})"


class _DaemonReadPool:
    """Reader calls run here, in daemon threads — not asyncio's default executor.

    A hung read cannot be interrupted and its thread cannot be killed; the
    worker exits via os._exit after writing its own tail. The default executor's
    threads are non-daemon and a hung one blocks the exit (verified: a process
    with a pending default-executor thread does not exit), so reads go
    here: a daemon thread, abandoned on timeout, dies with the process instead of
    holding it. One thread is enough for the heavy reads, which the semaphore
    serialises; the light ones have a pool of their own, a thread per slot.
    """

    def __init__(self, workers: int = 1) -> None:
        self._queue: queue.Queue = queue.Queue()
        for _ in range(workers):
            self.add_worker()

    def add_worker(self) -> None:
        threading.Thread(target=self._work, daemon=True, name="reader-call").start()

    def _work(self) -> None:
        while True:
            fn, future = self._queue.get()
            if future.cancelled():
                # Abandoned on timeout while still queued — never run it.
                continue
            try:
                future.set_result(fn())
            except BaseException as exc:  # noqa: BLE001 — carried on the future
                try:
                    future.set_exception(exc)
                except concurrent.futures.InvalidStateError:
                    # Cancelled mid-read (a bare Future stays PENDING while
                    # fn() runs, so the overrun cancel succeeds): the late
                    # result is discarded and the worker lives on.
                    pass

    def submit(self, fn):
        future: concurrent.futures.Future = concurrent.futures.Future()
        self._queue.put((fn, future))
        return future


_READ_POOL = _DaemonReadPool(workers=1)

# Returned by a read that overran its deadline; the late result is discarded.
_READ_TIMEOUT = "read_timeout"

# Because a read that lasts an hour must not blind the worker to what is posted
# meanwhile; the cadence the worker already idles on.
_RESAMPLE_S = 0.2


#: Left in a task's folder that a stop could not move back to the inbox.
HANDED_BACK = "handed_back"
#: Longer than a reading process may outlive its worker.
GIVE_BACK_WITHIN_S = 300.0
#: The reason of a refusal is there for an engine that was down; of a task it does not find it sends the file again.
KEEPS_REFUSED_S = 7 * 24 * 3600.0
FORGETS_EVERY_S = 3600.0


class Executor:
    def __init__(
        self,
        settings: Settings,
        spool: SpoolLayout,
        reader_overrides: dict[str, object] | None = None,
        warm_readers: bool = True,
        mark: str = "",
    ):
        self.settings = settings
        self.spool = spool
        self._mark = mark  # by it the keeper knows the beat of its own worker
        self.reader_overrides = reader_overrides or {}
        # The caller that never runs tasks (the API process) passes False:
        # warming would import runtimes this process will never parse with.
        self.warm_readers = warm_readers
        manifests, unavailable = discover_readers()
        # The factory is called here, at discovery: a reader that cannot be built
        # is unavailable from the start, not a surprise at the first task. The built instance is
        # discarded — readers are built per task, as before; this only proves the
        # declaration is buildable. A declared warm() runs here too, so the
        # reader's heavy imports land in this thread, not in a pool thread.
        verified: list = []
        for manifest in manifests:
            if manifest.build is None:
                unavailable.append(set_aside(
                    manifest, f"reader {manifest.name!r} declares no build factory"
                ))
                continue
            try:
                self._build(manifest)
            except Exception as exc:
                unavailable.append(set_aside(
                    manifest, f"build failed: {type(exc).__name__}: {exc}"
                ))
                continue
            verified.append(manifest)
        overrides = settings.readers.routing
        named = build_routing(verified, overrides, unavailable)
        self.wrong_names = {}  # by extension; a wrong name that would not act costs nothing but this line
        for item in wrong_names(overrides, verified, unavailable):
            log.warning("reader %s: %s", item.name, item.reason)
            if acting_reader(named, item.extensions[0]) == item.name:
                self.wrong_names[item.extensions[0]] = item
        for ext, rivals in named.items():
            if ext not in overrides and len(rivals) > 1:
                log.warning("%s is declared by %s: %s acts, readers.routing may name another",
                            ext, ", ".join(pair["reader"] for pair in rivals), acting_reader(named, ext))
        # Warmed in this one thread, because two pool threads importing one package see it half-built.
        # One that fails hands its formats to another, who is warmed in turn.
        warmed: set[str] = set()
        while self.warm_readers:
            routing = build_routing(verified, overrides, unavailable)
            acting = {acting_reader(routing, ext) for ext in routing} - warmed
            manifest = next((m for m in verified if m.warm is not None and m.name in acting), None)
            if manifest is None:
                break
            warmed.add(manifest.name)
            try:
                manifest.warm()
            except Exception as exc:
                verified.remove(manifest)
                unavailable.append(set_aside(manifest, f"warm failed: {type(exc).__name__}: {exc}"))
        # A list, not a name-keyed dict: two records may share a name (a
        # duplicate), and /health must show both, not collapse them.
        self.unavailable = unavailable
        self.manifests = {manifest.name: manifest for manifest in verified}
        self.routing = build_routing(verified, overrides, unavailable)
        self.roles = reader_roles(self.routing, verified, unavailable, self.wrong_names)
        self._semaphore = asyncio.Semaphore(settings.worker.concurrency)
        self._light_pool = _DaemonReadPool(workers=settings.worker.concurrency)
        # heavy_vlm runs one task at a time: the model server is a singleton for
        # calls, and concurrent heavy tasks would pile requests onto it and
        # stretch every deadline. A separate semaphore keeps light readers flowing.
        self._heavy_semaphore = asyncio.Semaphore(1)
        self._stopping = False
        self._waits_for_room = False
        self._beat_trouble: str | None = None
        # Tasks taken from the inbox and not settled yet, by their directory.
        self._in_hands: set[Path] = set()
        # Tasks that belong in the inbox and could not be moved there yet, until when that is tried.
        self._to_give_back: dict[Path, float] = {}
        # The strong model's pass; None — no such model is configured.
        self.pictures = PicturePass(settings, spool) if settings.pictures_model.url else None
        # Set when a heavy read overran its deadline: the worker finishes its tail
        # (outcomes, spool, events, last heartbeat) and then exits via os._exit.
        self._stop_reason: str | None = None
        # A hung light read costs a thread; the worker leaves once the lane is free of who held it then.
        self._hung = 0
        self._lane_turn = 0
        self._turn_of_the_first_hung = 0
        # Written beside every beat: /health and the intake name the readers by it.
        self._picture = asdict(picture_of(self.roles))

    def _write_heartbeat(self, stop_reason: str | None = None) -> None:
        """Write the heartbeat file; `stop_reason` rides it when the worker is
        stopping after a read that overran its deadline (the last beat carries it).
        """
        payload = {
            "pid": os.getpid(),
            "mark": self._mark,
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "rss_mb": round(current_rss_mb(), 1),
            "rss_peak_mb": round(peak_rss_mb(), 1),
            **self._picture,
        }
        if self.pictures is not None:
            payload["pictures"] = self.pictures.state()
        if stop_reason:
            payload["stop_reason"] = stop_reason
        temporary = self.spool.heartbeat_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        temporary.replace(self.spool.heartbeat_file)  # rename refuses an existing file on Windows

    def _mark_read_timeout(self) -> None:
        # A read overran its deadline. The call cannot be interrupted and
        # the thread cannot be killed, so the worker stops: it finishes its tail
        # (this task's outcome, spool, events, last heartbeat) and exits via
        # os._exit — the abandoned daemon thread dies with the process, and the
        # service brings up a new worker.
        self._stop_reason = "stopped: read did not fit within the deadline"
        self._stopping = True

    def _mark_light_hung(self) -> None:
        self._hung += 1
        self._light_pool.add_worker()
        if self._hung == 1:
            self._turn_of_the_first_hung = self._lane_turn

    def _leaving(self) -> bool:
        """Whether nothing new is taken any more."""
        if self._hung and not self._stopping:
            still_held = self._heavy_semaphore.locked() and self._lane_turn == self._turn_of_the_first_hung
            if not still_held or self._hung >= _MOST_HUNG:
                log.warning("worker leaves: %d reader(s) hung, their threads are lost", self._hung)
                self._stopping = True
        return self._stopping

    @asynccontextmanager
    async def _lane(self) -> AsyncIterator[None]:
        """The model server, held by one read or one pass over figures at a time."""
        async with self._heavy_semaphore:
            self._lane_turn += 1
            yield

    async def run(self) -> None:
        self.spool.ensure()
        self.spool.sweep("outbox")  # before the wait for room: the scraps may hold it
        beside = [
            asyncio.create_task(self._heartbeat_loop()),
            asyncio.create_task(forget_every_hour(self.spool, keeps_pictures=self.pictures is not None)),
        ]
        if self.pictures is not None:
            beside.append(asyncio.create_task(self.pictures.run()))
        try:
            recovered = heard = False
            while not self._leaving():
                # Not a file is read before /health can name its reader, or the engine sends it twice.
                heard = heard or self._beat_lands()
                if not heard or self._no_room():
                    await asyncio.sleep(1)
                    continue
                if not recovered:
                    self._recover_crashed()
                    recovered = True
                worked = await self._take_and_run_batch()
                if not worked:
                    await asyncio.sleep(0.2)
        finally:
            for task in beside:
                task.cancel()
            await asyncio.gather(*beside, return_exceptions=True)  # os._exit below waits for nobody
        # A heavy read overran its deadline: the worker is stopping. Write the last
        # heartbeat with the reason, then exit via os._exit — no interpreter
        # finalisation with a thread inside a model call (which risks a crash), and the spool
        # and events are already fsynced. The service brings up a new worker.
        if self._stop_reason is not None or self._hung:
            self._write_heartbeat(self._stop_reason or f"stopped: {self._hung} light reader(s) hung")
            os._exit(0)

    def _beat_lands(self) -> bool:
        """Whether the beat was written; why not is said in the log when that changes."""
        trouble = None
        try:
            self._write_heartbeat(self._stop_reason)
        except OSError as exc:  # the next one may land
            trouble = str(exc)
        if trouble and trouble != self._beat_trouble:
            log.warning("the beat is not written, and a new worker takes no file without it: %s", trouble)
        self._beat_trouble = trouble
        return trouble is None

    def _no_room(self) -> bool:
        """Whether the disk is too full to read by; said in the log when that changes."""
        shortage = self.spool.shortage(self.settings.limits.min_free_mb)
        if bool(shortage) != self._waits_for_room:
            log.warning("the worker waits: %s", shortage) if shortage else log.warning("the disk has room again")
        self._waits_for_room = bool(shortage)
        return self._waits_for_room

    # --- crash recovery -------------------------------------------------------

    def _recover_crashed(self) -> None:
        """Every task a killed process left without an outcome gets one, or goes back to the queue."""
        for half in self.spool.outbox.iterdir():
            if not half.is_dir():
                continue
            try:
                done = stored_state(half) == TaskState.DONE
            except (OSError, ValueError, KeyError, TypeError) as exc:
                log.warning("%s is kept, its status says nothing to this program: %r", half, exc)
                continue
            if not done:  # nobody can take it: without it the engine sends the file again
                shutil.rmtree(half, ignore_errors=True)
        for directory in sorted(self.spool.processing.iterdir()):
            if not directory.is_dir():
                continue
            if (directory / HANDED_BACK).exists():
                if not self._return_to_inbox(directory):
                    self._to_give_back[directory] = time.monotonic() + GIVE_BACK_WITHIN_S
                continue
            if (self.spool.outbox / directory.name).is_dir():  # it was out, only nobody was told
                self.spool.append_event({"task_id": directory.name, "state": "done", "reason": ""})
                shutil.rmtree(directory, ignore_errors=True)
                continue
            state = read_state(directory)
            if state == TaskState.REJECTED:
                self._recovered(directory, state, _reason_of(directory), "")
            elif state != TaskState.FAILED:  # that one is settled: the event precedes the mark, so nothing is owed
                self._recovered(directory, TaskState.FAILED, "crash", "worker died mid-task")
        for folder, state, reason in ((self.spool.rejected, TaskState.FAILED, "crash"),
                                      (self.spool.cancelled, TaskState.CANCELLED, "moved_by_engine")):
            for directory in folder.iterdir():
                if directory.is_dir() and read_state(directory) not in TERMINAL_STATES:
                    self._recovered(directory, state, reason, "the process that settled the task was ended")

    def _recovered(self, directory: Path, state: TaskState, reason: str, message: str) -> None:
        try:
            self._write_status(directory, state, reason, message)
        except OSError as exc:  # one task that cannot be marked must not keep the worker down
            log.warning("task %s could not be marked %s: %s", directory.name, state.value, exc)

    def _give_back(self, now: float) -> None:
        """Try again to move what somebody held open; what never lets go is a crash after all."""
        for directory, until in list(self._to_give_back.items()):
            if self._return_to_inbox(directory):
                del self._to_give_back[directory]
            elif now >= until:
                del self._to_give_back[directory]
                (directory / HANDED_BACK).unlink(missing_ok=True)
                self._write_status(directory, TaskState.FAILED, "crash", "the folder of the task is held by somebody")

    # --- taking and running ---------------------------------------------------

    async def _take_and_run_batch(self) -> bool:
        # Two windows: a heavy read holds the model server alone, lights flow beside it.
        limit = self.settings.worker.concurrency
        inbox = self._inbox_slots()
        # Remembered across resamples: the kind of a task does not change while it lies there.
        kinds: dict[str, bool] = {}
        running: set[asyncio.Task] = set()
        heavy: asyncio.Task | None = None
        worked = False
        first_error: BaseException | None = None
        try:
            while True:
                spent = False
                while not self._leaving() and not self._no_room():
                    # The lane is the model server: the heavy task in flight,
                    # or a figure pass of a light one.
                    reading = heavy is not None and not heavy.done()
                    lane_busy = reading or self._heavy_semaphore.locked()
                    lights = len(running) - (1 if reading else 0)
                    if lights >= limit and lane_busy:
                        # Neither window can take: the scan would only re-read
                        # specs it cannot use.
                        break
                    directory = next(inbox, None)
                    if directory is None:
                        spent = True
                        break
                    kind = kinds.get(directory.name)
                    if kind is None:
                        kind = self._peek_is_heavy(directory)
                        kinds[directory.name] = kind
                    if kind:
                        if lane_busy:
                            # Its lane is busy: it stays in the inbox, unmarked.
                            continue
                        slot = self._take(directory)
                        # Refused or taken alike, the directory has left this scan.
                        kinds.pop(directory.name, None)
                        if slot is None:
                            continue
                        heavy = asyncio.create_task(self._run_task(*slot))
                        running.add(heavy)
                        worked = True
                        continue
                    if lights >= limit:
                        # Light window full: the rest waits for a completion.
                        break
                    slot = self._take(directory)
                    kinds.pop(directory.name, None)
                    if slot is None:
                        continue
                    running.add(asyncio.create_task(self._run_task(*slot)))
                    worked = True
                if not running:
                    break
                # Bounded while the scan ran dry, so a task posted during a long read is seen.
                done, running = await asyncio.wait(
                    running,
                    timeout=_RESAMPLE_S if spent else None,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in done:
                    if task.cancelled():
                        continue
                    error = task.exception()
                    if error is not None and first_error is None:
                        first_error = error
                if first_error is not None:
                    break
                if spent:
                    inbox = self._inbox_slots()
            if running:
                # Stragglers finish their marks here — none left unretrieved.
                await asyncio.gather(*running, return_exceptions=True)
        except asyncio.CancelledError:
            # Collect the asyncio tasks; a reader thread already started runs on.
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)
            raise
        if first_error is not None:
            raise first_error
        return worked

    def _inbox_slots(self) -> Iterator[Path]:
        """Sorted takeable inbox dirs; the listing refreshes only when spent."""
        def scan() -> list[Path]:
            return sorted(
                d for d in self.spool.inbox.iterdir()
                if d.is_dir() and not d.name.startswith(".")
            )

        listing = scan()
        pos = 0
        while True:
            while pos < len(listing):
                yield listing[pos]
                pos += 1
            fresh = scan()
            # An identical listing means nothing moved — another cycle would repeat it forever.
            if not fresh or {d.name for d in fresh} == {d.name for d in listing}:
                return
            listing, pos = fresh, 0

    def _take(self, directory: Path) -> tuple[Path, TaskSpec] | None:
        """One take: rename the dir into processing/ and read its spec."""
        if not directory.is_dir() or directory.name.startswith("."):
            return None
        target = self.spool.processing / directory.name
        try:
            # One rename; cancel races the same way — the filesystem decides.
            directory.rename(target)
        except OSError:
            return None
        self._in_hands.add(target)
        spec = self._read_spec(target)
        if spec is None:
            self._write_status(target, TaskState.FAILED, "crash", "no readable spec.json")
            self._in_hands.discard(target)
            return None
        return target, spec

    def _read_spec(self, directory: Path) -> TaskSpec | None:
        spec_file = directory / "spec.json"
        if not spec_file.is_file():
            return None
        try:
            return TaskSpec.model_validate_json(spec_file.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            # Unreadable spec counts as absent — the sweep must reach the next entry.
            return None

    def _return_to_inbox(self, directory: Path) -> bool:
        """A task that was never read goes back to the inbox, as it was posted; whether it did.

        The fresh worker takes it from there like any task; this worker's marks
        (status, workdir) are undone, so nothing stale travels with it.
        """
        shutil.rmtree(directory / "work", ignore_errors=True)
        for name in ("status.json", "message.txt", HANDED_BACK):
            (directory / name).unlink(missing_ok=True)
        try:
            directory.rename(self.spool.inbox / directory.name)
        except OSError:
            # Windows moves no folder with an open file in it: by this note the next worker moves it.
            (directory / HANDED_BACK).touch()
            log.warning("task %s could not return to the inbox yet", directory.name)
            return False
        return True

    def hand_back(self) -> None:
        """Every task in hand goes back to the inbox: a stop is not the file's failure."""
        for directory in self._in_hands:
            self._return_to_inbox(directory)
        self._in_hands.clear()
        if self.pictures is not None:
            self.pictures.put_back()

    async def _run_task(self, directory: Path, spec: TaskSpec) -> None:
        try:
            await self._read_and_settle(directory, spec)
        finally:
            self._in_hands.discard(directory)

    async def _read_and_settle(self, directory: Path, spec: TaskSpec) -> None:
        self._write_status(directory, TaskState.RUNNING)
        self.spool.append_event(
            {"task_id": spec.task_id, "state": "running", "reason": ""}
        )
        started = time.monotonic()
        reader, reader_name, reader_version = self._reader_for(spec)
        workdir = directory / "work"
        workdir.mkdir(exist_ok=True)
        source = directory / f"file{spec.ext}"
        try:
            if isinstance(reader, Refusal):
                # The declaration says the reader is unavailable: the refusal
                # travels as the outcome, with the reason discovery recorded.
                outcome: Refusal | ResultFolder = reader
            elif reader is None:
                # The file was accepted, so somebody read it once and may be named again.
                outcome = Refusal(code="needs_runtime_unavailable", message=self._nobody_acts(spec.ext))
            else:
                if self._is_heavy(reader_name):
                    # A heavy read runs in a daemon thread with a deadline: a hung
                    # model call cannot be interrupted, so it must not hold the
                    # worker (semaphore and task) forever.
                    async with self._lane():
                        if self._stop_reason is not None:
                            # A read already overran its deadline in this batch:
                            # this task was never read. Hand it back to the
                            # inbox for a fresh worker instead of spending
                            # another full deadline on a read nobody asked for.
                            self._return_to_inbox(directory)
                            return
                        outcome = await self._read_within_deadline(
                            _READ_POOL, reader, source, workdir, spec.source_ref,
                            self.settings.limits.heavy_read_timeout_s,
                        )
                else:
                    async with self._semaphore:
                        outcome = await self._read_within_deadline(
                            self._light_pool, reader, source, workdir, spec.source_ref,
                            self.settings.limits.light_read_timeout_s,
                        )
        except ReaderReplaced as exc:
            log.warning("worker leaves: %s", exc)
            self._stopping = True
            self._return_to_inbox(directory)  # for the next worker, which comes up on that code
            return
        except ImportError as exc:
            # A reader whose runtime is missing or broken: a refusal, not a
            # crash. ModuleNotFoundError is an ImportError, so both land here;
            # the reason names the exception, the code says runtime unavailable.
            outcome = Refusal(
                code="needs_runtime_unavailable",
                message=f"reader failed to import its runtime: {type(exc).__name__}: {exc}",
            )
        except Exception as exc:  # a crash, not a refusal
            duration = time.monotonic() - started
            self._write_status(directory, TaskState.FAILED, "crash",
                               f"{type(exc).__name__}: {exc}",
                               reader_name, reader_version, duration)
            return
        duration = time.monotonic() - started
        if isinstance(outcome, Refusal):
            reason = REFUSAL_REASONS.get(outcome.code, outcome.code)
            self._write_status(directory, TaskState.REJECTED, reason, outcome.message,
                               reader_name, reader_version, duration)
            return
        # A document reader handed over embedded pictures (fig_N.png,
        # md empty); the second pass fills each fig_N.md with the pictures
        # reader's text, found by routing on .png — the core never learns its
        # name. It runs off the event loop, under the heavy semaphore, bounded by
        # a figure cap, a minimum side, sha256 dedup and a deadline; the per-figure
        # outcome goes to meta.yaml, so a silent empty is never reported as done.
        figure_outcomes: dict[int, str] = {}
        figure_timeout: dict | None = None
        if outcome.figures:
            figure_outcomes, figure_timeout = await self._fill_figure_text(
                outcome, workdir, spec.source_ref
            )
        meta = self._meta_of(spec, outcome, reader_name, reader_version, figure_outcomes, figure_timeout)
        # Off the loop: the chapters of a big book take seconds to write, and the beat must go on.
        written = await asyncio.to_thread(meta_text, meta)
        status = TaskStatus(state=TaskState.DONE, reason="", reader=reader_name,
                            reader_version=reader_version, duration_s=duration)
        try:
            self._publish_result(directory, spec, outcome, written, status)
        except OSError as exc:  # it costs this file a try, and not the worker with the files beside
            shutil.rmtree(self.spool.outbox / f".tmp-{spec.task_id}", ignore_errors=True)
            full = exc.errno in (errno.ENOSPC, errno.EDQUOT)
            self._write_status(directory, TaskState.FAILED, "disk_full" if full else "crash",
                               f"the result was not written: {exc}", reader_name, reader_version, duration)
            return
        self.spool.append_event(
            {"task_id": spec.task_id, "state": "done", "reason": ""}
        )
        shutil.rmtree(directory, ignore_errors=True)

    def _reader_for(
        self, spec: TaskSpec
    ) -> tuple[object | Refusal | None, str | None, int | None]:
        if spec.ext in self.reader_overrides:
            return self.reader_overrides[spec.ext], None, None
        wrong = self._wrongly_named(spec.ext)
        if wrong is not None:
            return wrong, None, None
        name = self._chosen_reader_name(spec)
        if name is None:
            return None, None, None
        return self._build_reader(name), name, self._reader_version(name)

    def _chosen_reader_name(self, spec: TaskSpec) -> str | None:
        """The reader this task routes to, without building it: the take asks
        the same question the run does, and a name is enough to answer it."""
        return acting_reader(self.routing, spec.ext, spec.reader)

    def _wrongly_named(self, ext: str) -> Refusal | None:
        wrong = self.wrong_names.get(ext)
        return wrong and Refusal(code="needs_runtime_unavailable", message=f"{wrong.name}: {wrong.reason}")

    def _reader_version(self, name: str) -> int | None:
        # An unavailable reader has no manifest in the map; its version is
        # unknown, and the refusal carries the reason instead.
        manifest = self.manifests.get(name)
        return manifest.version if manifest is not None else None

    def _nobody_acts(self, ext: str) -> str:
        spare = [manifest.name for manifest in self.roles.spare if ext in manifest.extensions]
        return f"no reader acts for {ext!r} now; installed and not named: {', '.join(spare) or 'none'}"

    def read_alone(self, path: Path, workdir: Path) -> ResultFolder | Refusal:
        """One file by the reader that acts for it, past the queue; the pictures inside stay unread."""
        ext = path.suffix.lower()
        name = acting_reader(self.routing, ext)
        reader = self._wrongly_named(ext) or (name and self._build_reader(name))
        if reader is None:
            return Refusal(code="unsupported_ext", message=self._nobody_acts(ext))
        return reader if isinstance(reader, Refusal) else reader.read(path, workdir)

    def _build(self, manifest) -> object:
        limits, model = self.settings.limits, self.settings.model
        return build_with(
            manifest,
            {"max_file_bytes": limits.max_file_bytes, "model_url": model.url, "model_name": model.name},
            {"deadline_s": limits.read_process_timeout_s, "memory_mb": limits.read_process_memory_mb},
        )

    def _build_reader(self, name: str) -> object | Refusal | None:
        # The core knows no reader by name: the declaration carries the factory
        # and the service's numbers travel
        # to it. A manifest always beats an unavailable record of the same name
        # — a duplicate declaration must not shadow the reader that won.
        manifest = self.manifests.get(name)
        if manifest is None:
            for item in self.unavailable:
                if item.name == name:
                    return Refusal(code="needs_runtime_unavailable", message=item.reason)
            return None
        if manifest.build is None:
            return Refusal(
                code="needs_runtime_unavailable",
                message=f"reader {name!r} declares no build factory",
            )
        try:
            return self._build(manifest)
        except Exception as exc:
            return Refusal(
                code="needs_runtime_unavailable",
                message=f"reader {name!r} failed to build: {type(exc).__name__}: {exc}",
            )

    def _peek_is_heavy(self, directory: Path) -> bool:
        """Whether the task waiting in the inbox needs the heavy lane.

        Read before the rename, because an unreadable spec is not heavy and the
        take marks it failed(crash) itself.
        """
        spec = self._read_spec(directory)
        if spec is None or spec.ext in self.reader_overrides:
            return False
        return self._is_heavy(self._chosen_reader_name(spec))

    def _is_heavy(self, reader_name: str | None) -> bool:
        # heavy_vlm readers run one task at a time: the model server is a
        # singleton for calls, so concurrent heavy tasks would pile requests
        # onto it and stretch every deadline.
        if reader_name is None:
            return False
        manifest = self.manifests.get(reader_name)
        return manifest is not None and manifest.resource_class == "heavy_vlm"

    async def _read_within_deadline(
        self, pool: _DaemonReadPool, reader: object, source: Path, workdir: Path,
        source_ref: str, default_s: float,
    ):
        """A read in a daemon thread with a per-read deadline.

        A read cannot be interrupted; on overrun the future is abandoned
        (the daemon thread dies with the process, the late result discarded), the
        outcome is `timeout` naming the file and its size. A hung model stops the
        worker after its tail, a hung light reader once the model is free.
        """
        timeout_s = await self._read_deadline(reader, source, default_s)
        future = asyncio.wrap_future(pool.submit(lambda: reader.read(source, workdir)))
        try:
            # Not wait_for: a TimeoutError of the reader's own would pass for this deadline.
            done, _ = await asyncio.wait({future}, timeout=timeout_s)
        finally:
            if not future.done():
                future.cancel()
        if done:
            return future.result()
        if pool is _READ_POOL:
            self._mark_read_timeout()
        else:
            self._mark_light_hung()
        try:
            size = source.stat().st_size
        except OSError:
            size = -1
        detail = _read_detail(source_ref, size, _file_pixels(source))
        log.warning("read timed out: %s", detail)
        return Refusal(code="timeout", message=f"read of {detail} did not fit within {timeout_s:g}s")

    async def _read_deadline(self, reader: object, source: Path, default_s: float) -> float:
        """The reader's own deadline for this file, else the configured one.

        A reader that knows the size of its work (pages of a PDF) reports it by
        `deadline_s(path)`; one that cannot, or answers nothing usable, gets the
        setting. The call runs off the event loop: counting pages opens the file.
        """
        return await asyncio.get_running_loop().run_in_executor(
            None, self._reported_deadline, reader, source, default_s
        )

    def _reported_deadline(self, reader: object, source: Path, default: float) -> float:
        report = getattr(reader, "deadline_s", None)
        if not callable(report):
            return default
        try:
            value = report(source)
        except Exception as exc:
            log.warning("reader deadline_s failed (%s: %s): the setting %gs applies",
                        type(exc).__name__, exc, default)
            return default
        if value is None:
            return default  # the reader could not count its work: not an error
        # A deadline is a finite positive number, never a bool (True is 1 second):
        # an infinite or NaN one would lift the bound that keeps a hung model from
        # holding the worker.
        usable = (
            isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0
        )
        if not usable:
            log.warning("reader deadline_s answered %r, not a deadline: the setting %gs applies",
                        value, default)
            return default
        return float(value)

    async def _fill_figure_text(
        self, outcome: ResultFolder, workdir: Path, source_ref: str
    ) -> tuple[dict[int, str], dict | None]:
        # The office reader handed over embedded pictures. Find the
        # pictures reader by ROUTING on .png (the core never learns its name),
        # run the whole pass OFF the event loop and UNDER the heavy semaphore
        # (the model is a singleton — one reader at a time), so the heartbeat and
        # the other tasks keep flowing. Returns the per-figure outcome for meta
        # and the hung picture's record when one of the reads timed out.
        if not outcome.figures:
            return {}, None
        if self.settings.pictures_model.url:
            # The strong model describes them later, over the published result.
            return {f.index: self._left_waiting(f) for f in outcome.figures}, None
        if self._stop_reason is not None:
            # The worker already saw a read overrun its deadline: the pass is
            # not started — every figure says it was skipped because of the
            # timeout. The office reader hands over pictures with empty md, so
            # not reading them loses no text of the document itself.
            return {f.index: "skipped:read_timeout" for f in outcome.figures}, None
        image_reader = self._pictures_reader()
        if image_reader is None or isinstance(image_reader, Refusal):
            # No pictures reader for .png: every figure is "unavailable", not a
            # silent empty md — the outcome reaches meta.yaml.
            log.warning(
                "no pictures reader for .png — %d figure(s) left unread",
                len(outcome.figures),
            )
            return {f.index: "unavailable" for f in outcome.figures}, None
        async with self._lane():
            return await asyncio.get_running_loop().run_in_executor(
                None, self._fill_figures, outcome, workdir, image_reader, source_ref
            )

    def _pictures_reader(self) -> object | Refusal | None:
        name = acting_reader(self.routing, ".png")
        return self._wrongly_named(".png") or (None if name is None else self._build_reader(name))

    def _left_waiting(self, figure: Figure) -> str:
        side = _png_min_side(figure.png)
        small = side is not None and side < self.settings.limits.min_figure_side
        return TOO_SMALL if small else "waiting"

    def _fill_figures(
        self, outcome: ResultFolder, workdir: Path, image_reader: object,
        source_ref: str,
    ) -> tuple[dict[int, str], dict | None]:
        # The bounded pass (runs in a worker thread): a figure cap, a minimum
        # side, sha256 dedup of identical pictures, and a deadline keep a document
        # with many pictures from freezing the worker. Every figure gets an
        # outcome; one not reached or failed keeps an empty md and says why.
        # Returns the per-figure outcomes and the hung picture's record.
        limits = self.settings.limits
        outcomes: dict[int, str] = {}
        seen: dict[str, str] = {}
        timeout_info: dict | None = None
        deadline = time.monotonic() + limits.figure_pass_timeout_s
        read = 0
        for pos, figure in enumerate(outcome.figures):
            if figure.md:
                outcomes[figure.index] = "text" if figure.md.strip() else "no_text"
                continue
            if self._stop_reason is not None:
                # Another read overran its deadline while this pass was queued:
                # the worker is leaving — this figure is not read, and says why.
                outcomes[figure.index] = "skipped:read_timeout"
                continue
            side = _png_min_side(figure.png)
            if side is not None and side < limits.min_figure_side:
                outcomes[figure.index] = TOO_SMALL
                continue
            digest = hashlib.sha256(figure.png).hexdigest()
            if digest in seen:
                # an identical picture (a logo repeated per page) — read once
                figure.md = seen[digest]
                outcomes[figure.index] = "text" if figure.md.strip() else "no_text"
                continue
            if read >= limits.max_figures_per_doc:
                outcomes[figure.index] = "skipped:figure_limit"
                continue
            if time.monotonic() >= deadline:
                outcomes[figure.index] = "skipped:pass_timeout"
                continue
            fig_path = workdir / f"fig_{figure.index}.png"
            fig_path.write_bytes(figure.png)
            # The read runs in a daemon thread with a per-read deadline: a hung
            # model call cannot be interrupted, so it must not hold the worker.
            future = _READ_POOL.submit(
                lambda p=fig_path: image_reader.read(p, workdir)
            )
            deadline_s = self._reported_deadline(image_reader, fig_path, limits.heavy_read_timeout_s)
            try:
                res = future.result(timeout=deadline_s)
            except TimeoutError as exc:
                if future.done():  # the reader's own, not this deadline
                    log.warning("figure %d failed to read: TimeoutError: %s", figure.index, exc)
                    outcomes[figure.index] = "error"
                    read += 1
                    continue
                self._mark_read_timeout()
                outcomes[figure.index] = "timeout"
                pixels = _png_pixels(figure.png)
                timeout_info = {
                    "index": figure.index,
                    "bytes": len(figure.png),
                    "pixels": (
                        f"{pixels[0]}x{pixels[1]}" if pixels is not None else None
                    ),
                }
                log.warning(
                    "figure read timed out: %s: %s",
                    source_ref,
                    _read_detail(
                        f"figure {figure.index}", len(figure.png), pixels
                    ),
                )
                # the worker is stopping: the rest of the pass is not read
                for rest in outcome.figures[pos + 1:]:
                    outcomes[rest.index] = "skipped:read_timeout"
                break
            except Exception as exc:
                log.warning(
                    "figure %d failed to read: %s: %s",
                    figure.index, type(exc).__name__, exc,
                )
                outcomes[figure.index] = "error"
                read += 1
                continue
            read += 1
            if isinstance(res, ResultFolder):
                text = res.markdown if res.figure_markdown is None else res.figure_markdown
                figure.md = seen[digest] = text
                outcomes[figure.index] = "text" if text.strip() else "no_text"
            else:
                # a refusal from the pictures reader — record its code, not silence
                outcomes[figure.index] = res.code
                log.warning("%s: figure %d was not read: %s: %s", source_ref, figure.index, res.code, res.message)
        return outcomes, timeout_info

    # --- writing results ------------------------------------------------------

    def _publish_result(
        self, processing_dir: Path, spec: TaskSpec, outcome: ResultFolder, meta: str, status: TaskStatus
    ) -> None:
        staging = self.spool.outbox / f".tmp-{spec.task_id}"
        if staging.exists():
            shutil.rmtree(staging)
        result = staging / "result"
        result.mkdir(parents=True)
        (result / "index.md").write_text(outcome.markdown, encoding="utf-8", newline="\n")
        for figure in outcome.figures:
            (result / f"fig_{figure.index}.png").write_bytes(figure.png)
            (result / f"fig_{figure.index}.md").write_text(
                figure_text(figure), encoding="utf-8", newline="\n")
        (result / "meta.yaml").write_text(meta, encoding="utf-8")
        # With the result, not after it: a folder without a status is a task nobody finishes.
        (staging / "status.json").write_text(status.model_dump_json(), encoding="utf-8")
        # spec.json travels with the result: dedup on a done task reads the key
        # from the outbox record (the processing directory is removed after done). Its time
        # says which task of the file is the current one, and a 409 may move it until the
        # very end: nothing slow may stand between this copy and the rename.
        spec_file = processing_dir / "spec.json"
        if spec_file.is_file():
            shutil.copy2(spec_file, staging / "spec.json")
        # One rename: the result becomes retrievable only at this moment, and
        # only after it — the event follows the publish, never precedes it.
        atomic_publish(staging, self.spool.outbox / spec.task_id)

    def _meta_of(
        self, spec: TaskSpec, outcome: ResultFolder,
        reader_name: str | None, reader_version: int | None,
        figure_outcomes: dict[int, str] | None = None,
        figure_timeout: dict | None = None,
    ) -> dict:
        meta = {
            "schema": SCHEMA_VERSION,
            "task_id": spec.task_id,
            "source": os.path.relpath(spec.source_ref, spec.target_path),
            "reader": reader_name,
            "reader_version": reader_version,
            "sha256": spec.sha256,
            # By it a text changed after it was laid is known.
            "text_sha256": hashlib.sha256(outcome.markdown.encode("utf-8")).hexdigest(),
        }
        # Per-figure outcome (text | no_text | unavailable | skipped:<why> | timeout |
        # waiting | error | the reader's refusal code): «no text» and «not read» stay distinguishable
        # in the result, so a silent empty fig_N.md is never reported as done.
        if outcome.figures:
            meta["figures"] = {
                str(figure.index): (figure_outcomes or {}).get(
                    figure.index, "unavailable"
                )
                for figure in outcome.figures
            }
        if outcome.pages is not None:
            meta["pages"] = outcome.pages
        if outcome.pages_unread:
            meta["pages_unread"] = {str(n): why for n, why in outcome.pages_unread.items()}
        if outcome.pictures_left:
            meta["pictures_not_taken"] = {
                "count": sum(outcome.pictures_left.values()),
                "pages": sorted(page for page in outcome.pictures_left if page),
            }
        if outcome.chapters is not None:
            meta["chapters"] = outcome.chapters
        if outcome.chapters_error:
            meta["chapters_error"] = outcome.chapters_error
        if outcome.text_lost:
            meta["text_lost"] = list(outcome.text_lost)
        if outcome.chapters_found is not None:
            meta["chapters_found"] = outcome.chapters_found
        if outcome.chapters_found_quiet:
            meta["chapters_found_quiet"] = outcome.chapters_found_quiet
        if outcome.page_lines:
            meta["page_lines"] = outcome.page_lines
        # The hung picture of this pass, with its size — the record a hang is
        # analysed from. Absent when no read timed out.
        if figure_timeout:
            meta["figure_timeout"] = figure_timeout
        return meta

    def _write_status(
        self, directory: Path, state: TaskState, reason: str = "", message: str = "",
        reader_name: str | None = None, reader_version: int | None = None, duration: float | None = None,
    ) -> None:
        event = {"task_id": directory.name, "state": state.value, "reason": reason}
        if state == TaskState.FAILED:
            # Event before the mark: a crash between writes costs a harmless duplicate, never a loss.
            self.spool.append_event(event)
        if message:
            (directory / "message.txt").write_text(message, encoding="utf-8")
        status = TaskStatus(
            state=state, reason=reason, reader=reader_name,
            reader_version=reader_version, duration_s=duration,
        )
        (directory / "status.json").write_text(status.model_dump_json(), encoding="utf-8")
        if state in (TaskState.REJECTED, TaskState.CANCELLED):
            self.spool.append_event(event)
        if state == TaskState.REJECTED:  # moved last: wherever this is cut short, the outcome is in the folder
            directory = directory.rename(self.spool.rejected / directory.name)
        if state in TERMINAL_STATES:
            drop_source(directory)

    # --- heartbeat and RSS watchdog -------------------------------------------

    async def _heartbeat_loop(self) -> None:
        interval = self.settings.heartbeat.worker_interval_s
        forgets_at = time.monotonic()
        while True:
            if time.monotonic() >= forgets_at:
                try:
                    self.spool.forget_refused(time.time() - KEEPS_REFUSED_S)
                except OSError as exc:  # the beat matters more than the cleanup
                    log.warning("old refusals could not be removed: %s", exc)
                forgets_at = time.monotonic() + FORGETS_EVERY_S
            rss = current_rss_mb()
            try:
                self._give_back(time.monotonic())
            except OSError as exc:
                log.warning("a task could not be given back: %s", exc)
            # The discovery picture rides the heartbeat; so does the stop reason
            # once a read has overran its deadline.
            self._beat_lands()
            # The watchdog: one rss ceiling for every worker class — the
            # model lives in its own server process now). Over it the worker
            # finishes the batch and exits; health goes unhealthy within
            # unhealthy_after_s.
            if should_stop(rss, self.settings):
                if not self._stopping:
                    log.warning("worker leaves: it holds %.0f MB, over %d MB", rss, self.settings.worker.max_rss_mb)
                self._stopping = True
            await asyncio.sleep(interval)
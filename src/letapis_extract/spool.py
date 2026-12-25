"""Spool: the service's internal storage — paths, atomic publication, event log.

The engine never reads or writes here; for it there are only transport addresses.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from letapis_extract.lock import locked
from letapis_extract.tasks.models import (
    DEDUP_STATES,
    TERMINAL_STATES,
    Event,
    TaskState,
)

log = logging.getLogger(__name__)

MB = 1024 * 1024
TASK_FOLDERS = ("inbox", "processing", "outbox", "cancelled", "rejected")


class SpoolLayout:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.inbox = self.root / "inbox"
        self.processing = self.root / "processing"
        self.outbox = self.root / "outbox"
        self.cancelled = self.root / "cancelled"
        self.rejected = self.root / "rejected"
        self.pictures = self.root / "pictures"  # descriptions, by picture
        self.worker_dir = self.root / "worker"
        self.heartbeat_file = self.worker_dir / "heartbeat"
        # One program and one worker over one queue: two would call each other's files failed.
        self.program_lock = self.worker_dir / "program.lock"
        self.worker_lock = self.worker_dir / "worker.lock"
        self.events_file = self.root / "events.jsonl"
        self._named: dict[tuple[str, str], list[str]] | None = None  # see tasks_on

    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            self.root.chmod(0o700)  # the texts of the documents lie here
        except OSError as exc:
            log.warning("%s stays open to other users of the machine: %s", self.root, exc)
        for name in TASK_FOLDERS:
            getattr(self, name).mkdir(parents=True, exist_ok=True)
        self.pictures.mkdir(parents=True, exist_ok=True)
        self.worker_dir.mkdir(parents=True, exist_ok=True)

    def sweep(self, folder: str) -> None:
        """Take away what an ended process was in the middle of writing into the folder."""
        for scrap in getattr(self, folder).glob(".tmp-*"):
            shutil.rmtree(scrap, ignore_errors=True)

    def forget_refused(self, before: float) -> None:
        """Take away the tasks that ended without a result before that moment: nobody else does."""
        for base in (self.rejected, self.cancelled, self.processing):
            for directory in base.iterdir():
                try:
                    old = (directory / "status.json").stat().st_mtime < before
                except OSError:  # not a task, or one the worker has yet to settle
                    continue
                if old and read_state(directory) in TERMINAL_STATES:
                    shutil.rmtree(directory, ignore_errors=True)

    def task_dir(self, folder: str, task_id: str) -> Path:
        return getattr(self, folder) / task_id

    def tasks_on(self, source_ref: str, sha256: str) -> list[Path]:
        """Directories of the queued, running and settled tasks on the key.

        Which tasks are on a key is read from the disk once and remembered: only the process that
        asks accepts new ones, and it tells of them by `remember`. Where a task lies now, and
        whether it is still there, is asked of the disk every time.
        """
        bases = (self.inbox, self.processing, self.outbox)
        if self._named is None:
            self._named = {}
            for base in bases:
                for name in sorted(os.listdir(base)) if base.is_dir() else ():
                    key = None if name.startswith(".") else _key_of(base / name)
                    if key is not None:
                        self.remember(name, *key)
        names = self._named.get((source_ref, sha256), ())
        return [base / name for base in bases for name in names if (base / name).is_dir()]

    def remember(self, task_id: str, source_ref: str, sha256: str) -> None:
        if self._named is not None:
            self._named.setdefault((source_ref, sha256), []).append(task_id)

    def shortage(self, min_free_mb: int, incoming_bytes: int = 0) -> str | None:
        """Why the disk has no room for the service to write, or None when it has."""
        there = next((place for place in (self.root, *self.root.parents) if place.is_dir()), self.root)
        free = shutil.disk_usage(there).free - incoming_bytes
        if free >= min_free_mb * MB:
            return None
        return f"{max(free, 0) // MB} MB would be free on the disk of {self.root}, {min_free_mb} MB are needed"

    def append_event(self, payload: dict) -> Event:
        """Append one event line under an exclusive lock (worker and API both write)."""
        with open(self.events_file, "a+b") as handle, locked(handle):
            last_id, line_is_whole = _end_of_log(handle)
            event = Event(
                event_id=last_id + 1,
                ts=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                **payload,
            )
            line = event.model_dump_json(exclude_none=True).encode() + b"\n"
            handle.write(line if line_is_whole else b"\n" + line)
            handle.flush()
            os.fsync(handle.fileno())
        return event

    def log_size(self) -> int:
        try:
            return self.events_file.stat().st_size
        except FileNotFoundError:
            return 0

    def events_since(self, offset: int) -> tuple[list[Event], int]:
        """The events of the whole lines past `offset` in the log, and the offset to ask from next."""
        size = self.log_size()
        if size == offset:
            return [], offset
        if size < offset:  # the log was begun anew
            offset = 0
        if not size:
            return [], 0
        with open(self.events_file, "rb") as handle:
            handle.seek(offset)
            data = handle.read()
        whole = data[: data.rfind(b"\n") + 1]
        return _events_in(whole.splitlines()), offset + len(whole)

    def read_events(
        self, after_id: int = 0, terminal_only: bool = False
    ) -> list[Event]:
        if not self.events_file.exists():
            return []
        with open(self.events_file, "rb") as handle:
            events = _events_in(handle)
        return [
            event for event in events
            if event.event_id > after_id
            and (not terminal_only or event.state in TERMINAL_STATES)
        ]


def _events_in(lines: Iterable[bytes]) -> list[Event]:
    events = []
    for line in lines:
        try:
            events.append(Event.model_validate_json(line))
        except ValueError:  # a blank or torn line yields no event; skipping beats a dead channel
            continue
    return events


def _end_of_log(handle: BinaryIO) -> tuple[int, bool]:
    """(id of the last event, whether the log ends with a whole line), read from its end."""
    size = handle.seek(0, os.SEEK_END)
    block = 4096
    while True:
        start = max(size - block, 0)
        handle.seek(start)
        data = handle.read(size - start)
        lines = data.split(b"\n")
        for line in reversed(lines[1:] if start else lines):
            try:
                return int(json.loads(line)["event_id"]), data.endswith(b"\n")
            except (ValueError, KeyError, TypeError):  # blank or torn: the one before it says
                continue
        if not start:
            return 0, not data or data.endswith(b"\n")
        block *= 8


def drop_source(directory: Path) -> None:
    """The copy of the file in a task that ended without a result: the engine sends it again if it wants to."""
    shutil.rmtree(directory / "work", ignore_errors=True)
    for copy in directory.glob("file*"):
        try:
            copy.unlink()
        except OSError as exc:  # Windows, and a reader that hung over it: it goes with the folder
            log.warning("%s stays: %s", copy, exc)


def atomic_publish(staging: Path, final: Path) -> None:
    """Move a prepared directory into place with one rename.

    The result becomes visible to observers only at the rename moment; a
    failed publication leaves no partial directory behind.
    """
    staging = Path(staging)
    final = Path(final)
    if not staging.is_dir():
        raise FileNotFoundError(f"no staging directory: {staging}")
    if final.exists():
        raise FileExistsError(f"target already exists: {final}")
    staging.rename(final)


def _key_of(directory: Path) -> tuple[str, str] | None:
    try:
        spec = json.loads((directory / "spec.json").read_text(encoding="utf-8"))
        return spec["source_ref"], spec["sha256"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def read_state(directory: Path) -> TaskState:
    status_file = directory / "status.json"
    if not status_file.is_file():
        return TaskState.ACCEPTED
    try:
        return TaskState(json.loads(status_file.read_text(encoding="utf-8"))["state"])
    except (OSError, ValueError, KeyError, TypeError):
        # OSError: a directory may vanish between glob and read — count it live, not a 500.
        return TaskState.ACCEPTED


def stored_state(directory: Path) -> TaskState | None:
    """The state the status file names, None when there is no file or it is torn.

    Raises when the file is there and cannot be read or says what this program does not know:
    for whoever is about to delete, that is not the same as «not done».
    """
    try:
        status = json.loads((directory / "status.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    return TaskState(status["state"])


# A file may have several tasks, and its current one is the last the engine sent or was named.
# The time of the task's spec.json says which: accepting a task sets it, naming it again moves
# it, and it travels with the task's folder.


def make_current(directory: Path) -> None:
    os.utime(directory / "spec.json")


def current_since(directory: Path) -> float:
    try:
        return (directory / "spec.json").stat().st_mtime
    except OSError:  # the folder has just gone: it hides no other task of the file
        return 0.0


def dedup_lookup(
    spool: SpoolLayout,
    source_ref: str,
    sha256: str,
    reader_versions: Mapping[str, int] | None = None,
    asked: str | None = None,
) -> str | None:
    """Return the task_id of an in-flight or done task on the same key, else None.

    The task directories are the single carrier: no index beside them (`tasks_on`).

    `reader_versions` maps each reader's name to its current version. A DONE
    task counts only if the reader that made it is still at the version that
    made it: the same bytes read by a changed reader are a new task, not a
    «409 already exists» that hands back the old result. Without the map every
    done task counts. A task in flight counts if it asks for the same reader as `asked`:
    whoever reads for `auto`, /health names him by then.
    """
    for directory in spool.tasks_on(source_ref, sha256):
        state = read_state(directory)
        if state not in DEDUP_STATES:
            continue
        if state != TaskState.DONE and directory.parent == spool.outbox:
            continue  # a result nobody can read: no event will come of it
        if state == TaskState.DONE and not _read_by_current_reader(directory, reader_versions):
            continue
        if state != TaskState.DONE and asked is not None and _reader_asked(directory) != asked:
            continue
        return directory.name
    return None


def _reader_asked(directory: Path) -> str:
    try:
        return json.loads((directory / "spec.json").read_text(encoding="utf-8")).get("reader") or "auto"
    except (OSError, ValueError, AttributeError):  # on its way to another folder: most ask for no reader by name
        return "auto"


def _read_by_current_reader(
    directory: Path, reader_versions: Mapping[str, int] | None
) -> bool:
    """Whether the done task's reader is at the version that read it."""
    if reader_versions is None:
        return True
    try:
        status = json.loads((directory / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    reader = status.get("reader")
    if reader is None:
        return True
    return reader_versions.get(reader) == status.get("reader_version")
"""The pass that describes the pictures of finished results, one at a time.

It runs beside the tasks and holds none of their lanes: the strong model lives on a node
that serves other work first, so a picture may wait for hours while the text of its
document is long published. There is no queue on the disk — what waits is read off the
results themselves, so a restart loses nothing but the call in flight.

What is described reaches the result as a revision (`revisions.py`) and a second `done`.
A revision costs the engine a whole archive and a look over its folder, so it is made for
a document, not for a picture; only a pass that got stuck gives away what it has.

One bad picture or document must not stop the others. A picture's attempt is written down
before the picture is touched, so whatever breaks on it, a sudden death of the worker
included, has cost it that attempt; one that leaves while the node thinks gives it back.
A document is worked over only through `_apart`, which sets a broken one aside. What fails
outside both is the pass's own trouble, and `/health` names it.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

import httpx
import yaml

from letapis_extract.config import Settings
from letapis_extract.readers.base import Figure, figure_text, labels_in
from letapis_extract.spool import SpoolLayout, current_since
from letapis_extract.tasks.models import TERMINAL_STATES
from letapis_extract.tasks.picture_store import PictureStore, after_failure, is_due, key_of
from letapis_extract.tasks.revisions import ANNOUNCED, TOO_SMALL, announced, latest_result, lay_revision, meta_text
from letapis_extract.tasks.strong_model import (
    Answer,
    fitting_size,
    pixel_limit,
    read_answer,
    request_body,
    why_not_now,
)

log = logging.getLogger(__name__)

T = TypeVar("T")

HEALTH_TIMEOUT_S = 5.0
# How soon a finished document is noticed when nothing waits.
IDLE_S = 5.0


# How long a description may lie unpublished while the rest of its document waits.
PUBLISH_AFTER_S = 3600.0


@dataclass(frozen=True)
class Document:
    directory: Path
    source_ref: str
    target_path: str
    waiting: tuple[str, ...]  # indexes of the figures this model has not read
    revision: int
    announced: int


@dataclass(frozen=True)
class Picture:
    key: str
    png: bytes
    labels: str
    record: dict | None


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _mapping(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _read_document(directory: Path, label: str) -> Document | None:
    """One finished task of the outbox; None when it is not finished or lacks its papers."""
    spec = _read_json(directory / "spec.json")
    source, target = spec.get("source_ref"), spec.get("target_path")
    if not isinstance(source, str) or not isinstance(target, str):
        return None
    if _read_json(directory / "status.json").get("state") != "done":
        return None
    try:
        meta = yaml.safe_load((latest_result(directory) / "meta.yaml").read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        return None
    if not isinstance(meta, dict):
        return None
    figures, models = _mapping(meta.get("figures")), _mapping(meta.get("figure_models"))
    revision = meta.get("revision")
    waiting = tuple(
        str(index) for index, outcome in figures.items()
        if outcome != TOO_SMALL and models.get(str(index)) != label
    )
    return Document(
        directory, source, target, waiting,
        revision if isinstance(revision, int) else 0, announced(directory),
    )


def _fitted(png: bytes, most: int, step: int) -> bytes:
    """The picture as the node takes it; one nobody can open goes as it is, the node judges."""
    from PIL import Image

    try:
        with Image.open(io.BytesIO(png)) as picture:
            size = fitting_size(*picture.size, most, step)
            if size == picture.size:
                return png
            smaller = picture.convert("RGB").resize(size, Image.Resampling.LANCZOS)
    except (OSError, ValueError, Image.DecompressionBombError):
        return png
    buffer = io.BytesIO()
    smaller.save(buffer, "PNG")
    return buffer.getvalue()


class PicturePass:
    def __init__(self, settings: Settings, spool: SpoolLayout) -> None:
        self.model = settings.pictures_model
        self.spool = spool
        self.store = PictureStore(spool.pictures)
        #: Why pictures wait although there are some; None — nothing holds them.
        self.standing: str | None = None
        #: Pictures without an outcome, as of the last step.
        self.waiting = 0
        #: Tasks whose folder broke the work on it: their pictures are not all counted as waiting.
        self.set_aside = 0
        self._limit = (self.model.max_pixels, 1)
        self._documents: dict[str, Document] = {}
        self._held: dict[str, float] = {}  # tasks whose folder broke the work on it, until when
        self._asked: dict[tuple[str, str], tuple[str, str]] = {}  # a figure's key and labels
        self._ended: set[str] = set()
        self._asking: Picture | None = None  # its attempt is written down, and the answer is not in

    def state(self) -> dict:
        """What `/health` says of the pass."""
        return {"model": self.model.label, "waiting": self.waiting, "set_aside": self.set_aside, "reason": self.standing}

    async def run(self) -> None:
        while True:
            try:
                pause = await self.step(time.time())
            except Exception as e:  # neither a picture's fault nor a document's: a full disk
                log.exception("the pass over pictures failed on a step")
                self.standing = f"failed:{type(e).__name__}"
                pause = self.model.busy_pause_s
            await asyncio.sleep(pause)

    async def step(self, now: float) -> float:
        """Publish a document or describe a picture, whichever is due; how long to wait after."""
        published = await asyncio.to_thread(self._publish_next, now)
        self.set_aside = sum(until > now for until in self._held.values())
        if published:
            return 0
        picture = await asyncio.to_thread(self._next, now)
        if picture is None:
            self.standing = None
            return IDLE_S
        self.standing = await self._why_not_now()
        if self.standing:
            return self.model.busy_pause_s
        self._asking = picture
        await self._keep(picture, self._failed(picture, "worker_died", now))
        try:
            answer = await self._answer(picture)
        except Exception as e:
            log.exception("a picture broke the pass")
            answer = Answer("picture", reason=f"failed:{type(e).__name__}")
        self._asking = None
        if answer.kind == "node":
            await self._keep(picture, picture.record)
            self.standing = answer.reason
            return self.model.busy_pause_s
        if answer.kind == "described":
            record = {
                "outcome": "text", "text": answer.text, "reason": "", "not_before": now, "at": now,
                "attempts": (picture.record["attempts"] if picture.record else 0) + 1,
            }
        else:
            record = self._failed(picture, answer.reason, now)
            log.warning("a picture was not described: %s, attempt %d", answer.reason, record["attempts"])
        await self._keep(picture, record)
        return 0

    def put_back(self) -> None:
        """The worker is told to leave: that is no failure of the picture it asks about."""
        if self._asking is not None:
            self._write(self._asking, self._asking.record)

    def _failed(self, picture: Picture, reason: str, now: float) -> dict:
        return after_failure(
            picture.record, reason, now, attempts=self.model.attempts, pause_s=self.model.retry_pause_s
        )

    async def _keep(self, picture: Picture, record: dict | None) -> None:
        await asyncio.to_thread(self._write, picture, record)

    def _write(self, picture: Picture, record: dict | None) -> None:
        """Write the picture's record; None — it has none, as before it was asked about."""
        if record is None:
            self.store.forget(picture.key)
        else:
            self.store.put(picture.key, {**record, "model": self.model.label})

    def _apart(self, name: str, now: float, work: Callable[..., T], *args) -> T | None:
        """`work` over one task's folder; None when it broke, and the folder is set aside."""
        try:
            return work(*args)
        except Exception:
            if self._held.get(name, now) <= now:  # said once a pause, not on every step
                log.exception("the pictures of %s are set aside", name)
                self._held[name] = now + self.model.retry_pause_s
            return None

    # --- the node ---------------------------------------------------------------

    async def _why_not_now(self) -> str | None:
        status, body = await self._call("GET", "/health", HEALTH_TIMEOUT_S)
        self._limit = pixel_limit(body, self.model.max_pixels)
        return why_not_now(status, body, self.model.name)

    async def _answer(self, picture: Picture) -> Answer:
        """The node's answer with the fault settled: the picture's or the node's."""
        # Outside the `try`: a worker over its memory limit here may be over it by this picture.
        png = await asyncio.to_thread(_fitted, picture.png, *self._limit)
        try:
            answer = await self._ask(picture, png)
            if answer.kind != "unsure":
                return answer
            # A node that is gone or was given another model failed by itself; one that is
            # well, if busy again, failed on this picture.
            now_is = await self._why_not_now()
            if now_is in (None, "node_busy"):
                return Answer("picture", reason=answer.reason)
            return Answer("node", reason=now_is)
        except asyncio.CancelledError:
            self._write(picture, picture.record)  # no await: the loop may be closing
            raise

    async def _ask(self, picture: Picture, png: bytes) -> Answer:
        status, body = await self._call(
            "POST", "/v1/chat/completions", self.model.call_timeout_s,
            request_body(png, picture.labels, self.model.name),
        )
        return read_answer(status, body, self.model.name)

    async def _call(
        self, method: str, path: str, timeout_s: float, body: dict | None = None
    ) -> tuple[int | None, object]:
        """The status and the parsed body; no status — no answer within the time."""
        try:
            async with asyncio.timeout(timeout_s), httpx.AsyncClient(timeout=None) as client:
                response = await client.request(method, self.model.url + path, json=body)
        except (httpx.HTTPError, OSError, TimeoutError):
            return None, None
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, None

    # --- what is described goes out ----------------------------------------------

    def _publish_next(self, now: float) -> bool:
        """Lay and announce one revision that is due, if any; counts what still waits."""
        due: tuple[Document, dict[str, dict]] | None = None
        waiting = 0
        for document in self._latest(now):
            read, open_left = self._apart(document.directory.name, now, self._read_so_far, document) or ({}, 0)
            waiting += open_left
            overdue = read and now - min(r["at"] for r in read.values()) >= PUBLISH_AFTER_S
            if due is None and self._held.get(document.directory.name, now) <= now and (
                document.revision > document.announced or (read and not open_left) or overdue
            ):
                due = document, read
        self.waiting = waiting
        if due is None:
            return False
        name = due[0].directory.name
        self._apart(name, now, self._publish, *due)
        self._documents.pop(name, None)  # read again as it now is
        return True

    def _read_so_far(self, document: Document) -> tuple[dict[str, dict], int]:
        """The records of the pictures with an outcome, and how many have none yet."""
        read: dict[str, dict] = {}
        open_left = 0
        for index in document.waiting:
            asked = self._question(document, index)
            if asked is None:
                continue
            record = self.store.get(asked[0])
            if record and record["outcome"]:
                read[index] = record
            else:
                open_left += 1
        return read, open_left

    def _publish(self, document: Document, read: dict[str, dict]) -> None:
        revision = document.revision
        if revision == document.announced:
            revision += 1
            lay_revision(document.directory, revision, self._changes(document, read, revision))
        # The event follows the folder, the mark follows the event: a worker that dies in
        # between announces twice, which is harmless, and never keeps silent.
        self.spool.append_event({
            "task_id": document.directory.name, "state": "done", "reason": "",
            "revision": revision, "target_path": document.target_path,
        })
        (document.directory / ANNOUNCED).write_text(str(revision), encoding="utf-8")

    def _changes(self, document: Document, read: dict[str, dict], revision: int) -> dict[str, str]:
        result = latest_result(document.directory)
        meta = yaml.safe_load((result / "meta.yaml").read_text(encoding="utf-8"))
        meta["revision"] = revision
        models = meta.setdefault("figure_models", {})
        changes = {}
        for index, record in read.items():
            meta["figures"][index] = record["outcome"]
            models[index] = self.model.label
            if record["text"]:  # a model that read nothing takes away no words of another
                labels = self._asked[document.directory.name, index][1]
                figure = Figure(index=int(index), png=b"", md=record["text"], labels=labels)
                changes[f"fig_{index}.md"] = figure_text(figure)
        changes["meta.yaml"] = meta_text(meta)
        return changes

    # --- what waits -------------------------------------------------------------

    def _next(self, now: float) -> Picture | None:
        """The first picture to ask about: the file sent last goes before the old ones."""
        for document in self._latest(now):
            picture = self._apart(document.directory.name, now, self._due_in, document, now)
            if picture is not None:
                return picture
        return None

    def _due_in(self, document: Document, now: float) -> Picture | None:
        for index in document.waiting:
            asked = self._question(document, index)
            if asked is None or not is_due(self.store.get(asked[0]), now):
                continue
            try:
                png = (document.directory / "result" / f"fig_{index}.png").read_bytes()
            except OSError:  # gone since it was first looked at
                del self._asked[document.directory.name, index]
                continue
            return Picture(asked[0], png, asked[1], self.store.get(asked[0]))
        return None

    def _question(self, document: Document, index: str) -> tuple[str, str] | None:
        """The key and the labels of a figure; None when its files are not there."""
        place = document.directory.name, index
        if place not in self._asked:
            result = document.directory / "result"
            try:
                png = (result / f"fig_{index}.png").read_bytes()
                labels = labels_in((result / f"fig_{index}.md").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            self._asked[place] = key_of(png, labels, self.model.label), labels
        return self._asked[place]

    def _latest(self, now: float) -> list[Document]:
        """Current tasks of files with something left to do, newest first; no file being read anew."""
        present = {d.name for d in self.spool.outbox.iterdir() if not d.name.startswith(".")}
        for name in present - self._documents.keys():
            document = self._apart(name, now, _read_document, self.spool.outbox / name, self.model.label)
            if document is not None:
                self._documents[name] = document
        for name in self._documents.keys() - present:
            del self._documents[name]
        since = {name: current_since(d.directory) for name, d in self._documents.items()}
        latest: dict[str, Document] = {}
        for name in sorted(since, key=since.__getitem__):
            latest[self._documents[name].source_ref] = self._documents[name]
        for source in self._being_read(now):
            latest.pop(source, None)
        left = [d for d in latest.values() if d.waiting or d.revision > d.announced]
        return sorted(left, key=lambda d: since[d.directory.name], reverse=True)

    def _being_read(self, now: float) -> set[str]:
        sources = {
            self._apart(directory.name, now, self._source_being_read, directory)
            for folder in (self.spool.inbox, self.spool.processing) for directory in folder.iterdir()
        }
        return sources - {None}

    def _source_being_read(self, directory: Path) -> str | None:
        if directory.name in self._ended:
            return None
        state = _read_json(directory / "status.json").get("state")
        if state in {ended.value for ended in TERMINAL_STATES}:
            self._ended.add(directory.name)  # a crashed task stays here for good
            return None
        source = _read_json(directory / "spec.json").get("source_ref")
        return source if isinstance(source, str) else None

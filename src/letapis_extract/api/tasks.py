"""Task API: posting as a stream, result pickup as a stream, cancellation.

The file travels once and as a stream: chunks are copied from the upload to the
spool, the whole file is never held in memory. The result is picked up as a single
archive, streamed in chunks; until it is ready the answer is 404, not an empty archive.
"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import tempfile
import uuid
import zipfile
from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.datastructures import Headers
from starlette.formparsers import MultiPartException, MultiPartParser

from letapis_extract.api.health import worker_picture
from letapis_extract.config import Settings
from letapis_extract.readers.registry import Picture
from letapis_extract.spool import SpoolLayout, dedup_lookup, drop_source, make_current, read_state
from letapis_extract.tasks.models import (
    SCHEMA_VERSION,
    TaskSpec,
    TaskState,
    TaskStatus,
    is_final,
    is_supported_schema,
)
from letapis_extract.tasks.revisions import latest_result

CHUNK = 65536
REQUIRED_FIELDS = ("source_ref", "ext", "size_bytes", "sha256", "target_path", "schema")

#: Room the `Content-Length` header is allowed before it refuses on its own.
#: The header carries the WHOLE multipart body — the boundaries and the seven
#: fields beside the file — so judging the file by it refused a file of exactly
#: the limit for its own framing. The two path fields are bounded by PATH_MAX
#: (4096 on Linux, 1024 on macOS) and 64 KiB is two orders of magnitude beyond:
#: a file within the limit is never refused by the header, while a request
#: declared far over the limit is refused before a byte of it is read.
HEADER_ALLOWANCE_BYTES = 65536


class TooBigPart(Exception):
    """A part of the upload passed the limit while the body was still read."""

    def __init__(self, size: int, limit: int) -> None:
        super().__init__(f"{size} bytes over limit {limit}")
        self.size = size
        self.limit = limit


class FileBoundedMultipartParser(MultiPartParser):
    """The parser that bounds the FILE, which starlette's does not.

    `max_part_size` is checked only while `file is None` — on the fields — so a
    file part went to its spool with no cap (`starlette/formparsers.py`,
    `on_part_data`). This counts the file parts as they arrive and raises at the
    limit; `parse()` re-raises out of `parser.write()`, so the request stream is
    left unread past that point and the rest of the upload never reaches the
    disk. Counted across the file parts together: the limit is what lands.
    """

    def __init__(
        self,
        headers: Headers,
        stream: AsyncGenerator[bytes, None],
        *,
        max_file_bytes: int,
        max_files: int | float = 1000,
        max_fields: int | float = 1000,
    ) -> None:
        super().__init__(headers, stream, max_files=max_files, max_fields=max_fields)
        self._max_file_bytes = max_file_bytes
        self._file_bytes = 0

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self._current_part.file is not None:
            self._file_bytes += end - start
            if self._file_bytes > self._max_file_bytes:
                raise TooBigPart(self._file_bytes, self._max_file_bytes)
        super().on_part_data(data, start, end)


def _declared_length(request: Request) -> int | None:
    """What the `Content-Length` header claims, or None when it claims nothing."""
    header = request.headers.get("content-length")
    if header is None:
        return None
    try:
        return int(header)
    except ValueError:
        return None


def _locate(spool: SpoolLayout, task_id: str) -> Path | None:
    for _ in range(2):  # a task on its way from the inbox passes behind the first look
        for folder in ("outbox", "processing", "inbox", "rejected", "cancelled"):
            candidate = getattr(spool, folder) / task_id
            if candidate.is_dir():
                return candidate
    return None


MESSAGE_LIMIT = 1000


def _status_of(directory: Path) -> TaskStatus | None:
    try:
        return TaskStatus.model_validate_json(
            (directory / "status.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None


def _message_of(directory: Path) -> str | None:
    try:
        return (directory / "message.txt").read_text(encoding="utf-8")[:MESSAGE_LIMIT]
    except OSError:
        return None


def _reject(
    spool: SpoolLayout, task_id: str, reason: str, detail: str, http_status: int = 422
) -> JSONResponse:
    """Store the rejected task and report it: state carries the reason, not a new code.

    The size limit has its own HTTP code (413); everything else answers 422 —
    an unfamiliar schema is «not a separate code».
    """
    directory = spool.rejected / task_id
    directory.mkdir(parents=True, exist_ok=True)
    status = TaskStatus(state=TaskState.REJECTED, reason=reason)
    (directory / "status.json").write_text(status.model_dump_json(), encoding="utf-8")
    (directory / "rejection.txt").write_text(detail, encoding="utf-8")
    spool.append_event({"task_id": task_id, "state": "rejected", "reason": reason})
    return JSONResponse(
        status_code=http_status,
        content={"task_id": task_id, "state": "rejected", "reason": reason, "detail": detail},
    )


def _disk_full(detail: str) -> JSONResponse:
    """The service's own trouble, not the file's: nothing is stored, and the engine sends it again."""
    return JSONResponse(status_code=507, content={"reason": "disk_full", "detail": detail})


def _already_exists(spool: SpoolLayout, task_id: str) -> JSONResponse:
    """Name the engine an earlier task of the file: from here on it is the file's current one."""
    for _ in range(2):  # the worker may move the folder between the look and the mark
        directory = _locate(spool, task_id)
        if directory is None:
            break
        try:
            make_current(directory)
            break
        except FileNotFoundError:
            continue
    return JSONResponse(
        status_code=409,
        content={"task_id": task_id, "reason": "already_exists"},
        headers={"Location": f"/v1/tasks/{task_id}"},
    )


def create_tasks_router(
    settings: Settings,
    spool: SpoolLayout,
    own: Picture,
) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/tasks", status_code=202)
    async def create_task(request: Request):
        try:
            # The size first: a file that is too big stays so, whatever room there is.
            declared = _declared_length(request)
            if declared is not None and declared > settings.limits.max_file_bytes + HEADER_ALLOWANCE_BYTES:
                return _reject(spool, uuid.uuid4().hex[:16], "too_big",
                               f"{declared} bytes over limit {settings.limits.max_file_bytes}", http_status=413)
            shortage = spool.shortage(settings.limits.min_free_mb, declared or 0)
            if shortage:
                return _disk_full(shortage)
            return await take_in(request)
        except OSError as exc:
            if exc.errno not in (errno.ENOSPC, errno.EDQUOT):
                raise
            return _disk_full(str(exc))

    async def take_in(request: Request):
        # The limit is the FILE's and it holds with or without a
        # `Content-Length`: the body is parsed by a parser that
        # counts the file part and stops at the limit, so an oversize upload is
        # refused before the rest of it is read. `request.form()` cannot do
        # that — starlette spools the file part with no cap. The header, where
        # it is, is an early refusal only: it carries the whole body, boundaries
        # and fields included, so it may not judge the file by itself.
        limit = settings.limits.max_file_bytes
        content_type = request.headers.get("content-type", "")
        if not content_type.lower().startswith("multipart/form-data"):
            form = await request.form()
        else:
            try:
                async with aclosing(request.stream()) as stream:
                    parser = FileBoundedMultipartParser(
                        request.headers, stream, max_file_bytes=limit
                    )
                    form = await parser.parse()
            except TooBigPart as e:
                return _reject(
                    spool, uuid.uuid4().hex[:16], "too_big", str(e), http_status=413
                )
            except MultiPartException as e:
                return JSONResponse(
                    status_code=400,
                    content={"reason": "bad_multipart", "detail": e.message},
                )
        fields = {key: form.get(key) for key in form.keys() if key != "file"}
        upload = form.get("file")

        for field in REQUIRED_FIELDS:
            if not fields.get(field):
                return JSONResponse(
                    status_code=422,
                    content={"reason": "missing_field", "field": field},
                )
        if upload is None:
            return JSONResponse(status_code=422, content={"reason": "missing_file"})

        source_ref = str(fields["source_ref"])
        ext = str(fields["ext"])
        declared_sha = str(fields["sha256"])
        target_path = str(fields["target_path"])
        try:
            declared_size = int(str(fields["size_bytes"]))
        except ValueError:
            return JSONResponse(status_code=422, content={"reason": "bad_size_bytes"})

        try:
            schema_value = int(str(fields["schema"]))
        except ValueError:
            schema_value = -1
        if not is_supported_schema(schema_value):
            # Unrecognized major → rejected(schema_unsupported), not a separate code.
            return _reject(spool, uuid.uuid4().hex[:16], "schema_unsupported",
                           f"schema {schema_value}, service speaks {SCHEMA_VERSION}")

        picture = worker_picture(spool) or own  # the same word as in /health, by which the engine sends
        if not picture.takes(ext):
            return _reject(spool, uuid.uuid4().hex[:16], "ext",
                           f"no reader covers {ext!r}")

        if declared_size > limit:
            return _reject(spool, uuid.uuid4().hex[:16], "too_big",
                           f"{declared_size} bytes over limit {limit}", http_status=413)

        asked = str(fields.get("reader") or "auto")
        versions = picture.version_of(ext, asked)

        # Fast path: a task on the same key is already in flight or done — 409
        # with its task_id; the bytes of the second copy are not written to the spool.
        existing = dedup_lookup(spool, source_ref, declared_sha, versions, asked)
        if existing is not None:
            return _already_exists(spool, existing)

        task_id = uuid.uuid4().hex[:16]
        staging = spool.inbox / f".tmp-{task_id}"
        try:
            staging.mkdir(parents=True)
            digest = hashlib.sha256()
            size = 0
            target_file = staging / f"file{ext}"
            try:
                with target_file.open("wb") as out:
                    while chunk := await upload.read(CHUNK):
                        size += len(chunk)
                        digest.update(chunk)
                        out.write(chunk)
            finally:
                await upload.close()

            if size > limit:
                shutil.rmtree(staging, ignore_errors=True)
                return _reject(spool, task_id, "too_big",
                               f"{size} bytes over limit {limit}", http_status=413)

            if digest.hexdigest() != declared_sha:
                # Metadata does not match the payload: the request is invalid, no task.
                shutil.rmtree(staging, ignore_errors=True)
                return JSONResponse(
                    status_code=422,
                    content={"reason": "sha256_mismatch",
                             "computed": digest.hexdigest(), "declared": declared_sha},
                )

            # The race: between the fast path and the copy, another task on the key
            # could have been accepted. The copy is discarded, the bytes are not stored.
            existing = dedup_lookup(spool, source_ref, declared_sha, versions, asked)
            if existing is not None:
                shutil.rmtree(staging, ignore_errors=True)
                return _already_exists(spool, existing)

            spec = TaskSpec(
                schema=schema_value,
                task_id=task_id,
                source_ref=source_ref,
                ext=ext,
                size_bytes=size,
                sha256=digest.hexdigest(),
                reader=asked,
                target_path=target_path,
            )
            (staging / "spec.json").write_text(
                spec.model_dump_json(by_alias=True), encoding="utf-8"
            )
            status = TaskStatus(state=TaskState.ACCEPTED, reason="")
            (staging / "status.json").write_text(status.model_dump_json(), encoding="utf-8")
            # The rename is the moment of acceptance: the worker takes a complete directory.
            staging.rename(spool.inbox / task_id)
            spool.remember(task_id, source_ref, spec.sha256)
        except OSError:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        spool.append_event({"task_id": task_id, "state": "accepted", "reason": ""})
        return JSONResponse(
            status_code=202,
            content={"task_id": task_id, "state": "accepted", "schema": SCHEMA_VERSION},
            headers={"Location": f"/v1/tasks/{task_id}"},
        )

    @router.get("/v1/tasks/{task_id}")
    def get_task(task_id: str):
        # A name with a leading dot is a half-uploaded staging directory, not a task.
        directory = None if task_id.startswith(".") else _locate(spool, task_id)
        if directory is None:
            return JSONResponse(status_code=404, content={"reason": "no_such_task"})
        status = _status_of(directory)  # looked at once: the worker writes it meanwhile
        if status is None and directory.parent.name == "outbox":  # published whole, so never «not yet»
            return JSONResponse(status_code=404, content={"reason": "no_such_task"})
        state = status.state if status is not None else TaskState.ACCEPTED
        reason = status.reason if status is not None else ""
        return {
            "task_id": task_id,
            "state": state.value,
            "reason": reason,
            "final": is_final(state, reason),
            "reader": status.reader if status is not None else None,
            "reader_version": status.reader_version if status is not None else None,
            "message": _message_of(directory),
        }

    @router.get("/v1/tasks/{task_id}/result")
    def get_result(task_id: str):
        directory = _locate(spool, task_id)
        if directory is None:
            return JSONResponse(status_code=404, content={"reason": "no_such_task"})
        try:
            result_dir = latest_result(directory)
            ready = directory.parent.name == "outbox" and read_state(directory) == TaskState.DONE and result_dir.is_dir()
        except FileNotFoundError:  # Python 3.11 lists a folder that is gone by raising
            ready = False
        if not ready:
            # Not ready is not a refusal but a wait; one taken away since it was found is not waited for.
            reason = "not_ready" if _locate(spool, task_id) else "no_such_task"
            return JSONResponse(status_code=404, content={"reason": reason})

        handle, archive_path = tempfile.mkstemp(suffix=".zip", prefix="result-")
        os.close(handle)
        try:
            os.utime(directory / "status.json")  # fetched now: it is kept for as long from here on
            with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
                for item in sorted(result_dir.iterdir()):
                    archive.write(item, item.name)
        except Exception:
            Path(archive_path).unlink(missing_ok=True)
            if directory.is_dir():
                raise
            return JSONResponse(status_code=404, content={"reason": "no_such_task"})  # taken away meanwhile

        def stream():
            try:
                with open(archive_path, "rb") as archive:
                    while chunk := archive.read(CHUNK):
                        yield chunk
            finally:
                Path(archive_path).unlink(missing_ok=True)

        return StreamingResponse(
            stream(),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{task_id}.zip"'},
        )

    @router.post("/v1/tasks/{task_id}/cancel")
    def cancel_task(task_id: str):
        directory = spool.inbox / task_id
        try:
            directory.rename(spool.cancelled / task_id)
        except OSError:
            # The worker took the task in the meantime, or it is not in the inbox.
            current = _locate(spool, task_id)
            if current is None:
                return JSONResponse(status_code=404, content={"reason": "no_such_task"})
            state = read_state(current)
            if state == TaskState.RUNNING:
                # Cancellation does not kill a running reader: it runs to done.
                return JSONResponse(
                    status_code=409,
                    content={"reason": "state_does_not_accept_cancel", "state": "running"},
                )
            return JSONResponse(
                status_code=409,
                content={"reason": "state_does_not_accept_cancel", "state": state.value},
            )
        status = TaskStatus(state=TaskState.CANCELLED, reason="moved_by_engine")
        (spool.cancelled / task_id / "status.json").write_text(
            status.model_dump_json(), encoding="utf-8"
        )
        spool.append_event(
            {"task_id": task_id, "state": "cancelled", "reason": "moved_by_engine"}
        )
        drop_source(spool.cancelled / task_id)
        return JSONResponse(
            status_code=200,
            content={"task_id": task_id, "state": "cancelled", "reason": "moved_by_engine"},
        )

    return router
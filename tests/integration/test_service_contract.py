"""Integration: the service contract end to end.

The service stands in-process with the executor embedded — the same code paths
the two-process serve+worker use; the two-process form is checked by the manual
run. Heartbeat and status intervals are compressed by config: the contract's
numbers are defaults, not the test's property.

Tests only set input: config, files in the temp spool, HTTP calls. Nothing is
patched, killed or hung.
"""

from __future__ import annotations

import hashlib
import json
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from letapis_extract.config import load_settings
from letapis_extract.readers.base import Refusal, ResultFolder
from letapis_extract.server import create_app
from letapis_extract.spool import SpoolLayout
from letapis_extract.tasks.models import TERMINAL_STATES

CONFIG_BODY = """
server:
  host: 127.0.0.1
  port: 8199
  event_poll_s: 0.05
spool:
  path: {spool}
limits:
  max_file_bytes: {max_file_bytes}
heartbeat:
  worker_interval_s: 0.2
  # The contract's own staleness number, not a compressed one: a beat that is
  # fresh under load keeps the lamp ok, and the exact age is a unit property.
  unhealthy_after_s: 30
  status_tick_s: 30
  heartbeat_max_s: 90
worker:
  concurrency: 2
  max_rss_mb: 2048
"""


def make_xlsx(path: Path, rows: list[list[str]]) -> Path:
    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    wb.save(path)
    return path


def make_service(
    tmp_path: Path,
    *,
    embed_executor: bool = True,
    max_file_bytes: int = 10_000_000,
    reader_overrides: dict | None = None,
):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        CONFIG_BODY.format(spool=tmp_path / "spool", max_file_bytes=max_file_bytes),
        encoding="utf-8",
    )
    settings = load_settings(cfg)
    spool = SpoolLayout(tmp_path / "spool")
    app = create_app(
        settings, spool,
        embed_executor=embed_executor,
        reader_overrides=reader_overrides,
    )
    client = TestClient(app, base_url="http://127.0.0.1")
    client.__enter__()
    return client, spool


def submit(
    client: TestClient,
    xlsx: Path,
    *,
    source_ref: str = "docs/report.xlsx",
    target_path: str = "docs/.letapis/report.xlsx",
    sha256: str | None = None,
    ext: str | None = None,
    schema: int = 1,
    reader: str = "auto",
    headers: dict[str, str] | None = None,
):
    data = {
        "schema": str(schema),
        "source_ref": source_ref,
        "ext": ext if ext is not None else xlsx.suffix,
        "size_bytes": str(xlsx.stat().st_size),
        "sha256": sha256 or hashlib.sha256(xlsx.read_bytes()).hexdigest(),
        "reader": reader,
        "target_path": target_path,
    }
    with xlsx.open("rb") as handle:
        return client.post(
            "/v1/tasks",
            data=data,
            files={"file": (xlsx.name, handle, "application/octet-stream")},
            headers=headers,
        )


def wait_event(spool: SpoolLayout, task_id: str, timeout: float = 60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for event in spool.read_events(after_id=0):
            if event.task_id == task_id and event.state in TERMINAL_STATES:
                return event
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} never reached a terminal state")


def find_task_dir(spool: SpoolLayout, task_id: str) -> Path | None:
    from letapis_extract.spool import TASK_FOLDERS

    for folder in TASK_FOLDERS:
        candidate = getattr(spool, folder) / task_id
        if candidate.is_dir():
            return candidate
    return None


# --- happy path: posted, done, archive fetched ---------------------------


def test_submit_done_and_fetch_archive(tmp_path: Path) -> None:
    client, spool = make_service(tmp_path)
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["Отчёт", "Число"], ["строка", "42"]])
    response = submit(client, xlsx)
    assert response.status_code == 202, response.text
    task_id = response.json()["task_id"]
    assert response.headers["location"].endswith(task_id)

    event = wait_event(spool, task_id)
    assert event.state.value == "done"
    assert event.reason == ""

    result = client.get(f"/v1/tasks/{task_id}/result")
    assert result.status_code == 200
    assert result.headers["content-type"] == "application/zip"
    import io

    import yaml

    with zipfile.ZipFile(io.BytesIO(result.content)) as archive:
        names = archive.namelist()
        assert "index.md" in names
        assert "meta.yaml" in names
        markdown = archive.read("index.md").decode("utf-8")
        assert "42" in markdown
        meta = yaml.safe_load(archive.read("meta.yaml").decode("utf-8"))
    assert meta["reader"] == "docling_office"
    # source is the path from the result folder back to the original:
    # two levels up from .letapis/<name>/ (../../report.xlsx)
    assert meta["source"] == "../../report.xlsx"
    client.close()


def test_event_log_records_transitions(tmp_path: Path) -> None:
    client, spool = make_service(tmp_path)
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["a", "1"]])
    task_id = submit(client, xlsx).json()["task_id"]
    wait_event(spool, task_id)
    states = [e.state.value for e in spool.read_events(after_id=0) if e.task_id == task_id]
    assert states == ["accepted", "running", "done"]
    client.close()


# --- deduplication by (source_ref, sha256) -----------------------------------


def test_duplicate_submit_while_inflight_returns_409(tmp_path: Path) -> None:
    # No executor: the task stays in the inbox — the 409 path of an in-flight key.
    client, spool = make_service(tmp_path, embed_executor=False)
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["a", "1"]])
    first = submit(client, xlsx)
    assert first.status_code == 202
    second = submit(client, xlsx)
    assert second.status_code == 409
    assert second.json()["task_id"] == first.json()["task_id"]
    client.close()


def test_duplicate_submit_after_done_returns_409(tmp_path: Path) -> None:
    # 409 «already exists» covers queued, running, or done tasks; this probe
    # pins the done edge — the outbox record must carry the key.
    client, spool = make_service(tmp_path)
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["a", "1"]])
    first = submit(client, xlsx)
    assert first.status_code == 202
    task_id = first.json()["task_id"]
    wait_event(spool, task_id)
    second = submit(client, xlsx)
    assert second.status_code == 409
    assert second.json()["task_id"] == task_id
    client.close()


def test_a_done_task_of_an_older_reader_version_is_read_again(tmp_path: Path) -> None:
    # The reader changed since the result was made: the same bytes are a new task, not a 409
    # that hands back the old result. The old version is the input: the done record's status.
    client, spool = make_service(tmp_path)
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["a", "1"]])
    first = submit(client, xlsx)
    task_id = first.json()["task_id"]
    wait_event(spool, task_id)
    status_file = spool.outbox / task_id / "status.json"
    status = json.loads(status_file.read_text(encoding="utf-8"))
    status["reader_version"] = status["reader_version"] - 1
    status_file.write_text(json.dumps(status), encoding="utf-8")
    second = submit(client, xlsx)
    assert second.status_code == 202
    assert second.json()["task_id"] != task_id
    client.close()


def test_health_names_the_readers_with_their_version(tmp_path: Path) -> None:
    client, _ = make_service(tmp_path)
    body = client.get("/health").json()
    reader = next(r for r in body["readers"] if r["name"] == "docling_office")
    assert ".xlsx" in reader["extensions"]
    assert isinstance(reader["version"], int)
    client.close()


# --- refusals by code ----------------------------------------------------------


def test_too_big_returns_413(tmp_path: Path) -> None:
    client, spool = make_service(tmp_path, max_file_bytes=10)
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["a", "1"]])
    response = submit(client, xlsx)
    assert response.status_code == 413
    event = wait_event(spool, response.json()["task_id"])
    assert (event.state.value, event.reason) == ("rejected", "too_big")
    client.close()


def test_the_size_refusal_comes_before_the_body_is_read(tmp_path: Path) -> None:
    """The handler judges the size from the `Content-Length` header and answers
    413 without parsing the form — `request.form()` first spools the whole body
    (a 5 GB upload written to disk before the refusal). The header is the input
    here: it claims 5 MB over a 1 MB limit while the real body is a small xlsx."""
    client, spool = make_service(tmp_path, max_file_bytes=1_000_000)
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["a", "1"]])
    response = submit(client, xlsx, headers={"content-length": "5000000"})
    assert response.status_code == 413
    assert response.json()["reason"] == "too_big"
    event = wait_event(spool, response.json()["task_id"])
    assert (event.state.value, event.reason) == ("rejected", "too_big")
    assert (spool.rejected / response.json()["task_id"] / "rejection.txt").read_text(
        encoding="utf-8"
    ).startswith("5000000 bytes"), "the refusal quoted the parsed body, not the header"
    client.close()


BOUNDARY = "letapis-test-boundary-9f3a"


def multipart_body(fields: dict[str, str], filename: str, payload: bytes) -> bytes:
    """One multipart body built by hand — the boundary is needed to send the
    same bytes with no `Content-Length`."""
    out = bytearray()
    for name, value in fields.items():
        out += f"--{BOUNDARY}\r\n".encode()
        out += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        out += f"{value}\r\n".encode()
    out += f"--{BOUNDARY}\r\n".encode()
    out += (
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode()
    out += payload
    out += f"\r\n--{BOUNDARY}--\r\n".encode()
    return bytes(out)


def test_a_file_exactly_at_the_limit_is_accepted(tmp_path: Path) -> None:
    """The other edge of the class: `Content-Length` carries the
    WHOLE multipart body — boundaries and seven fields beside the file — so
    comparing it with the file's limit refused a file of exactly the limit for
    its own framing. The limit is the file's, and the file here is exactly it."""
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["a", "1"]])
    client, spool = make_service(
        tmp_path, embed_executor=False, max_file_bytes=xlsx.stat().st_size
    )
    response = submit(client, xlsx)
    assert response.status_code == 202, (
        f"a file of exactly the limit was refused for the framing of its request: "
        f"{response.status_code} {response.text}"
    )
    client.close()


def test_an_oversize_upload_is_refused_before_the_rest_of_the_body_is_read(
    tmp_path: Path,
) -> None:
    """With no `Content-Length` the refusal has to come from the
    size guard, not from the end of the body.

    The tail is cut short on purpose, and that is what tells the two apart. A
    service that parses to the end never completes the file part and answers
    422 `missing_file` — the answer came from the last byte of the body. A
    service that stops at the limit answers 413 for the size: the tail was
    never read, and with it the bytes that would have gone to the disk. A whole
    body proves nothing here — the post-copy check refuses it too, only after
    every byte of it landed.
    """
    payload = b"x" * 5000
    client, spool = make_service(tmp_path, embed_executor=False, max_file_bytes=1000)
    body = multipart_body(
        {
            "schema": "1",
            "source_ref": "docs/big.xlsx",
            "ext": ".xlsx",
            "size_bytes": "10",
            "sha256": hashlib.sha256(payload).hexdigest(),
            "reader": "auto",
            "target_path": "docs/.letapis/big.xlsx",
        },
        "big.xlsx",
        payload,
    )
    truncated = body[: len(body) - 40]
    response = client.post(
        "/v1/tasks",
        content=iter([truncated]),
        headers={"content-type": f"multipart/form-data; boundary={BOUNDARY}"},
    )
    assert response.status_code == 413, (
        f"an upload over the limit was answered {response.status_code} "
        f"{response.text}: the body was parsed to its end instead of stopping "
        "at the size guard"
    )
    assert response.json()["reason"] == "too_big"
    client.close()


def test_unsupported_ext_is_rejected(tmp_path: Path) -> None:
    client, spool = make_service(tmp_path)
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["a", "1"]])
    response = submit(client, xlsx, ext=".zip")
    assert response.status_code == 422
    event = wait_event(spool, response.json()["task_id"])
    assert (event.state.value, event.reason) == ("rejected", "ext")
    client.close()


def test_unknown_schema_is_rejected_not_a_new_code(tmp_path: Path) -> None:
    client, spool = make_service(tmp_path)
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["a", "1"]])
    response = submit(client, xlsx, schema=99)
    assert response.status_code == 422
    event = wait_event(spool, response.json()["task_id"])
    assert (event.state.value, event.reason) == ("rejected", "schema_unsupported")
    client.close()


def test_sha_mismatch_is_refused_without_a_task(tmp_path: Path) -> None:
    client, spool = make_service(tmp_path)
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["a", "1"]])
    response = submit(client, xlsx, sha256="ff" * 32)
    assert response.status_code == 422
    assert response.json()["reason"] == "sha256_mismatch"
    # No task and no event: the request itself is invalid.
    from letapis_extract.spool import TASK_FOLDERS

    for folder in TASK_FOLDERS:
        assert not any(p.is_dir() for p in getattr(spool, folder).iterdir()), folder
    assert not any(spool.read_events(after_id=0))
    client.close()


# --- fetching the result --------------------------------------------------------


def test_a_status_that_cannot_be_read_this_moment_breaks_the_answer(tmp_path: Path) -> None:
    client, spool = make_service(tmp_path, embed_executor=False)
    task_id = submit(client, make_xlsx(tmp_path / "a.xlsx", [["x"]])).json()["task_id"]
    (spool.inbox / task_id / "status.json").chmod(0)
    assert client.get(f"/v1/tasks/{task_id}").json()["state"] == "accepted"
    assert client.get(f"/v1/tasks/{task_id}/result").status_code == 404


def test_result_before_done_is_404(tmp_path: Path) -> None:
    client, spool = make_service(tmp_path, embed_executor=False)
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["a", "1"]])
    task_id = submit(client, xlsx).json()["task_id"]
    response = client.get(f"/v1/tasks/{task_id}/result")
    assert response.status_code == 404
    assert response.json()["reason"] == "not_ready"
    client.close()


def test_result_of_unknown_task_is_404(tmp_path: Path) -> None:
    client, spool = make_service(tmp_path, embed_executor=False)
    response = client.get("/v1/tasks/nope/result")
    assert response.status_code == 404
    assert response.json()["reason"] == "no_such_task"
    client.close()


def test_result_fetch_is_idempotent(tmp_path: Path) -> None:
    client, spool = make_service(tmp_path)
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["a", "1"]])
    task_id = submit(client, xlsx).json()["task_id"]
    wait_event(spool, task_id)
    first = client.get(f"/v1/tasks/{task_id}/result")
    second = client.get(f"/v1/tasks/{task_id}/result")
    assert first.status_code == second.status_code == 200
    assert first.content == second.content
    client.close()


# --- cancellation ------------------------------------------------------------------


def test_cancel_before_start_moves_task(tmp_path: Path) -> None:
    client, spool = make_service(tmp_path, embed_executor=False)
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["a", "1"]])
    task_id = submit(client, xlsx).json()["task_id"]
    response = client.post(f"/v1/tasks/{task_id}/cancel")
    assert response.status_code == 200
    assert response.json()["state"] == "cancelled"
    event = wait_event(spool, task_id)
    assert (event.state.value, event.reason) == ("cancelled", "moved_by_engine")
    assert (spool.cancelled / task_id).is_dir()
    client.close()


def test_cancel_of_done_task_is_409(tmp_path: Path) -> None:
    client, spool = make_service(tmp_path)
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["a", "1"]])
    task_id = submit(client, xlsx).json()["task_id"]
    wait_event(spool, task_id)
    response = client.post(f"/v1/tasks/{task_id}/cancel")
    assert response.status_code == 409
    client.close()


class SlowLightReader:
    """Stands in for a light reader that takes time: cancel during running."""

    def __init__(self, delay: float = 1.5):
        self.delay = delay

    def read(self, path: Path, workdir: Path) -> ResultFolder | Refusal:
        time.sleep(self.delay)
        return ResultFolder(markdown="# slow\n")


def test_cancel_of_running_light_task_is_409_and_task_finishes(tmp_path: Path) -> None:
    client, spool = make_service(tmp_path, reader_overrides={".xlsx": SlowLightReader()})
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["a", "1"]])
    task_id = submit(client, xlsx).json()["task_id"]
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        directory = find_task_dir(spool, task_id)
        if directory and directory.parent.name == "processing":
            break
        time.sleep(0.05)
    else:
        pytest.fail("task never entered processing")
    response = client.post(f"/v1/tasks/{task_id}/cancel")
    assert response.status_code == 409
    event = wait_event(spool, task_id)
    assert event.state.value == "done"
    client.close()


# --- event channel --------------------------------------------------------


def test_done_event_arrives_without_request(tmp_path: Path) -> None:
    client, spool = make_service(tmp_path)
    with client.websocket_connect("ws://127.0.0.1/v1/events") as ws:
        xlsx = make_xlsx(tmp_path / "t.xlsx", [["a", "1"]])
        task_id = submit(client, xlsx).json()["task_id"]
        message = ws.receive_json()
        assert message["task_id"] == task_id
        assert message["state"] == "done"
    client.close()


def test_missed_returns_terminal_events_since_mark(tmp_path: Path) -> None:
    client, spool = make_service(tmp_path)
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["a", "1"]])
    first_id = submit(client, xlsx).json()["task_id"]
    wait_event(spool, first_id)
    mark = max(e.event_id for e in spool.read_events(after_id=0))
    second_id = submit(client, xlsx, source_ref="docs/second.xlsx").json()["task_id"]
    wait_event(spool, second_id)
    response = client.get("/v1/events/missed", params={"after": mark})
    assert response.status_code == 200
    events = response.json()
    assert [e["task_id"] for e in events] == [second_id]
    assert all(e["state"] in {"done", "failed", "rejected", "cancelled"} for e in events)
    client.close()


def test_events_channel_survives_a_torn_journal_line(tmp_path: Path) -> None:
    # A torn line mid-journal must not kill missed or the websocket tailer.
    client, spool = make_service(tmp_path, embed_executor=False)
    spool.ensure()
    spool.append_event({"task_id": "ok1", "state": "done", "reason": ""})
    with open(spool.events_file, "a", encoding="utf-8") as handle:
        handle.write("{not json at all\n")
    spool.append_event({"task_id": "ok2", "state": "done", "reason": ""})

    response = client.get("/v1/events/missed", params={"after": 0})
    assert response.status_code == 200, response.text
    assert [e["task_id"] for e in response.json()] == ["ok1", "ok2"]

    with client.websocket_connect("ws://127.0.0.1/v1/events") as ws:
        # The start mark is computed right after accept (api/events.py), so ok3 cannot precede it.
        spool.append_event({"task_id": "ok3", "state": "done", "reason": ""})
        message = ws.receive_json()
        assert message["task_id"] == "ok3"
    client.close()


# --- liveness -----------------------------------------------------------------


def test_health_ok_with_living_worker(tmp_path: Path) -> None:
    client, spool = make_service(tmp_path)
    # The worker's first beat is the event that it is up and discovering: wait
    # for the heartbeat file rather than poll /health against the clock. The
    # threshold is the contract's number, so a beat fresh under load keeps the
    # lamp ok; the exact age is covered by the unit probe with age as input.
    deadline = time.monotonic() + 30
    while not spool.heartbeat_file.is_file():
        assert time.monotonic() < deadline, "the worker never wrote a heartbeat"
        time.sleep(0.05)
    body = client.get("/health").json()
    assert body["state"] == "ok"
    assert body["queue_depth"] == 0
    assert body["workers"], "the living worker is not reported"
    assert body["version"]
    client.close()


def test_health_shows_the_memory_the_living_worker_wrote(tmp_path: Path) -> None:
    client, spool = make_service(tmp_path)
    deadline = time.monotonic() + 30
    while not spool.heartbeat_file.is_file():
        assert time.monotonic() < deadline, "the worker never wrote a heartbeat"
        time.sleep(0.05)
    [worker] = client.get("/health").json()["workers"]
    assert worker.get("rss_mb", 0) > 0, worker
    assert worker.get("rss_peak_mb", 0) > 0, worker
    client.close()


def test_health_unhealthy_without_worker(tmp_path: Path) -> None:
    client, spool = make_service(tmp_path, embed_executor=False)
    body = client.get("/health").json()
    assert body["state"] == "unhealthy"
    client.close()


def test_health_busy_with_queue_and_living_worker(tmp_path: Path) -> None:
    # Input: a fresh heartbeat file and two queued tasks, no executor.
    client, spool = make_service(tmp_path, embed_executor=False)
    spool.ensure()
    from datetime import datetime, timezone

    spool.heartbeat_file.write_text(
        json.dumps(
            {
                "pid": 4242,
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        ),
        encoding="utf-8",
    )
    xlsx = make_xlsx(tmp_path / "t.xlsx", [["a", "1"]])
    submit(client, xlsx, source_ref="docs/one.xlsx")
    submit(client, xlsx, source_ref="docs/two.xlsx")
    body = client.get("/health").json()
    assert body["state"] == "busy"
    assert body["queue_depth"] == 2
    client.close()


# --- a reader that refuses -------------------------------------------------------


def test_crashed_processing_task_becomes_failed_crash(tmp_path: Path) -> None:
    # Input: a task left in processing/ as if the worker died mid-parse.
    spool = SpoolLayout(tmp_path / "spool")
    spool.ensure()
    task_dir = spool.processing / "crashed-1"
    task_dir.mkdir()
    (task_dir / "spec.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "task_id": "crashed-1",
                "source_ref": "docs/c.xlsx",
                "ext": ".xlsx",
                "size_bytes": 1,
                "sha256": "ee" * 32,
                "reader": "auto",
                "target_path": "docs/.letapis/c.xlsx",
            }
        ),
        encoding="utf-8",
    )
    (task_dir / "file.bin").write_bytes(b"partial")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(CONFIG_BODY.format(spool=tmp_path / "spool", max_file_bytes=10_000_000), encoding="utf-8")
    settings = load_settings(cfg)
    app = create_app(settings, spool, embed_executor=True)
    client = TestClient(app, base_url="http://127.0.0.1")
    client.__enter__()
    event = wait_event(spool, "crashed-1", timeout=10)
    assert (event.state.value, event.reason) == ("failed", "crash")
    client.close()
"""GET /v1/tasks/{id} — the state of a task, its reason and whether the reason is final.

The spool directories are the input: a task is a directory with `spec.json`, and
`status.json` once a worker has written one. The
answer is read from them and nothing is changed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from letapis_extract.api.tasks import create_tasks_router
from letapis_extract.config import Settings
from letapis_extract.readers.registry import Picture
from letapis_extract.spool import SpoolLayout


@pytest.fixture
def spool(tmp_path: Path) -> SpoolLayout:
    layout = SpoolLayout(tmp_path / "spool")
    layout.ensure()
    return layout


@pytest.fixture
def client(spool: SpoolLayout) -> TestClient:
    app = FastAPI()
    app.include_router(create_tasks_router(Settings(), spool, Picture([], [], [])))
    return TestClient(app, base_url="http://127.0.0.1")


def put_task(
    spool: SpoolLayout,
    folder: str,
    task_id: str,
    status: dict | None = None,
    message: str | None = None,
) -> Path:
    directory = getattr(spool, folder) / task_id
    directory.mkdir(parents=True)
    (directory / "spec.json").write_text(
        json.dumps({"task_id": task_id, "source_ref": "docs/a.xlsx", "sha256": "0" * 64}),
        encoding="utf-8",
    )
    if status is not None:
        (directory / "status.json").write_text(json.dumps(status), encoding="utf-8")
    if message is not None:
        (directory / "message.txt").write_text(message, encoding="utf-8")
    return directory


def test_a_done_task_answers_done_with_its_reader(spool, client) -> None:
    put_task(spool, "outbox", "t-done", {"state": "done", "reason": "", "reader": "docling_office", "reader_version": 3})

    answer = client.get("/v1/tasks/t-done")

    assert answer.status_code == 200
    assert answer.json() == {
        "task_id": "t-done",
        "state": "done",
        "reason": "",
        "final": None,
        "reader": "docling_office",
        "reader_version": 3,
        "message": None,
    }


def test_a_task_in_flight_has_no_reason_and_no_finality(spool, client) -> None:
    put_task(spool, "processing", "t-run", {"state": "running", "reason": ""})
    put_task(spool, "inbox", "t-new")

    running = client.get("/v1/tasks/t-run").json()
    posted = client.get("/v1/tasks/t-new").json()

    assert (running["state"], running["reason"], running["final"]) == ("running", "", None)
    assert (posted["state"], posted["reason"], posted["final"]) == ("accepted", "", None)


def test_a_cancelled_task_is_not_a_refusal(spool, client) -> None:
    put_task(spool, "cancelled", "t-cancel", {"state": "cancelled", "reason": "moved_by_engine"})

    body = client.get("/v1/tasks/t-cancel").json()

    assert (body["state"], body["reason"], body["final"]) == ("cancelled", "moved_by_engine", None)


@pytest.mark.parametrize(
    ("folder", "state", "reason", "final"),
    [
        ("rejected", "rejected", "too_big", True),
        ("rejected", "rejected", "ext", True),
        ("rejected", "rejected", "schema_unsupported", True),
        ("rejected", "rejected", "corrupt_input", True),
        ("rejected", "rejected", "no_text", True),
        ("rejected", "rejected", "needs_runtime_unavailable", False),
        ("rejected", "rejected", "converter_timeout", False),
        ("rejected", "rejected", "timeout", False),
        ("processing", "failed", "crash", False),
        ("rejected", "rejected", "a_reason_nobody_named_yet", False),
    ],
)
def test_the_service_says_which_refusals_are_final(spool, client, folder, state, reason, final) -> None:
    put_task(spool, folder, "t-1", {"state": state, "reason": reason})

    body = client.get("/v1/tasks/t-1").json()

    assert (body["state"], body["reason"], body["final"]) == (state, reason, final)


def test_an_unknown_task_is_no_such_task(client) -> None:
    answer = client.get("/v1/tasks/never-posted")

    assert answer.status_code == 404
    assert answer.json() == {"reason": "no_such_task"}


def test_a_half_uploaded_task_is_no_such_task(spool, client) -> None:
    (spool.inbox / ".tmp-half").mkdir()

    answer = client.get("/v1/tasks/.tmp-half")

    assert answer.status_code == 404
    assert answer.json() == {"reason": "no_such_task"}


def test_the_message_comes_with_the_state_and_is_cut(spool, client) -> None:
    put_task(spool, "rejected", "t-msg", {"state": "rejected", "reason": "corrupt_input"}, message="x" * 5000)

    body = client.get("/v1/tasks/t-msg").json()

    assert body["message"] == "x" * 1000


def test_asking_twice_gives_one_answer_and_changes_nothing(spool, client) -> None:
    directory = put_task(spool, "rejected", "t-1", {"state": "rejected", "reason": "timeout"}, message="slow")
    before = sorted(p.name for p in directory.iterdir())

    first = client.get("/v1/tasks/t-1").json()
    second = client.get("/v1/tasks/t-1").json()

    assert first == second
    assert sorted(p.name for p in directory.iterdir()) == before
    assert first["final"] is False

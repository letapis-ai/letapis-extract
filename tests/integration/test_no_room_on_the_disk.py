"""A disk without room, asked of the service as a floor no disk has: a refusal with a reason, and a worker that waits."""

from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from letapis_extract.config import load_settings
from letapis_extract.server import create_app
from letapis_extract.spool import SpoolLayout
from tests.integration.test_service_contract import make_xlsx, submit

NO_DISK_HAS_MB = 10**12


def _service(tmp_path: Path, **kwargs) -> tuple[TestClient, SpoolLayout]:
    config = tmp_path / "config.yaml"
    config.write_text(json.dumps({
        "spool": {"path": str(tmp_path / "spool")}, "limits": {"min_free_mb": NO_DISK_HAS_MB},
        "heartbeat": {"worker_interval_s": 0.1},
    }))
    spool = SpoolLayout(tmp_path / "spool")
    return TestClient(create_app(load_settings(config), spool, **kwargs), base_url="http://127.0.0.1"), spool


def test_a_file_is_taken_with_no_room_for_it(tmp_path: Path) -> None:
    client, spool = _service(tmp_path)
    with client:
        answer = submit(client, make_xlsx(tmp_path / "a.xlsx", [["a"]]))
        assert (answer.status_code, answer.json()["reason"]) == (507, "disk_full")
        assert "MB" in answer.json()["detail"]
        assert not [*spool.inbox.iterdir(), *spool.rejected.iterdir()]


def test_health_calls_a_service_without_room_fit(tmp_path: Path) -> None:
    client, _ = _service(tmp_path)
    with client:
        health = client.get("/health").json()
    assert health["state"] == "unhealthy"
    assert "MB" in health["disk_full"]


def test_a_worker_without_room_writes_about_the_task_left_behind(tmp_path: Path) -> None:
    client, spool = _service(tmp_path, embed_executor=True)
    left = spool.processing / "left"
    left.mkdir()
    (left / "spec.json").write_text(json.dumps({
        "schema": 1, "task_id": "left", "source_ref": "a.xlsx", "ext": ".xlsx", "size_bytes": 1,
        "sha256": "0" * 64, "target_path": "a",
    }))
    with client:
        deadline = time.monotonic() + 30
        while not spool.heartbeat_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert spool.heartbeat_file.exists()
        assert spool.read_events() == []


def test_a_file_over_the_limit_is_told_to_come_again_when_there_is_room(tmp_path: Path) -> None:
    client, _ = _service(tmp_path)
    with client:
        answer = client.post("/v1/tasks", headers={"Content-Length": str(900 * 2**20)}, content=b"")
        assert (answer.status_code, answer.json()["reason"]) == (413, "too_big")

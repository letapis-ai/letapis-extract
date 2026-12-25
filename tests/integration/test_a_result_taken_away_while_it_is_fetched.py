"""An engine asks for a result in the minute the worker takes it away."""

from __future__ import annotations

import io
import json
import os
import threading
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from letapis_extract.config import Settings
from letapis_extract.server import create_app
from letapis_extract.spool import SpoolLayout

PICTURES = 400
LONG_AGO = time.time() - 30 * 24 * 3600


@pytest.fixture
def served(tmp_path: Path):
    spool = SpoolLayout(tmp_path / "spool")
    with TestClient(create_app(Settings(), spool, embed_executor=False), base_url="http://127.0.0.1") as client:
        yield client, spool


def _landed(spool: SpoolLayout, name: str) -> Path:
    directory = spool.outbox / name
    (directory / "result").mkdir(parents=True)
    noise = os.urandom(20_000)
    for number in range(PICTURES):
        (directory / "result" / f"fig_{number}.png").write_bytes(noise)
    (directory / "spec.json").write_text(json.dumps({"source_ref": name, "sha256": name}))
    (directory / "status.json").write_text(json.dumps({"state": "done", "reason": ""}))
    for place in ("result", "spec.json", "status.json"):
        os.utime(directory / place, (LONG_AGO, LONG_AGO))
    return directory


def test_a_fetched_result_is_gone_before_the_engine_can_ask_again(served) -> None:
    from letapis_extract.tasks.forgetting import forget_results

    client, spool = served
    _landed(spool, "t1")
    assert client.get("/v1/tasks/t1/result").status_code == 200
    forget_results(spool, time.time() - 24 * 3600, keeps_pictures=False)
    assert client.get("/v1/tasks/t1/result").status_code == 200


def test_an_engine_gets_a_piece_of_an_archive_or_a_failure(served) -> None:
    from letapis_extract.tasks.forgetting import forget_results

    client, spool = served
    directory = _landed(spool, "t1")
    answers = []
    engine = threading.Thread(target=lambda: answers.append(client.get("/v1/tasks/t1/result")))
    engine.start()
    while (directory / "status.json").stat().st_mtime < LONG_AGO + 60 and engine.is_alive():
        pass  # the fetch marks the result first and packs it after
    forget_results(spool, time.time() + 60, keeps_pictures=False)
    engine.join()
    assert not directory.exists()
    if answers[0].status_code == 200:  # packed before it was taken away
        with zipfile.ZipFile(io.BytesIO(answers[0].content)) as archive:
            assert archive.testzip() is None and len(archive.namelist()) == PICTURES
    else:
        assert (answers[0].status_code, answers[0].json()) == (404, {"reason": "no_such_task"})

"""Descriptions reach a result that was already handed over: a new revision, and a second `done`.

The engine forgets a finished task, so the event is all it learns by. The node and the
helpers are those of the pass itself (`test_strong_model_pass.py`).
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from letapis_extract.config import Settings
from letapis_extract.server import create_app
from letapis_extract.spool import SpoolLayout
from tests.integration.test_strong_model_pass import NAME, Node, _pass, _result, node, spool  # noqa: F401

HOUR = 3600.0


async def _steps(pictures, *moments: float) -> None:
    for moment in moments:
        await pictures.step(moment)


def _revisions(spool: SpoolLayout) -> list[tuple]:
    return [(e.task_id, e.state.value, e.revision, e.target_path) for e in spool.read_events()]


def _fetched(spool: SpoolLayout, task_id: str) -> dict[str, str]:
    client = TestClient(create_app(Settings(), spool), base_url="http://127.0.0.1")
    answer = client.get(f"/v1/tasks/{task_id}/result")
    assert answer.status_code == 200, answer.text
    with zipfile.ZipFile(io.BytesIO(answer.content)) as archive:
        return {name: archive.read(name).decode() for name in archive.namelist()}


async def test_a_description_never_reaches_the_engine(node: Node, spool: SpoolLayout) -> None:
    directory = _result(spool, "a", ["volts", "amperes"])
    before = {p.name: p.read_bytes() for p in (directory / "result").iterdir()}
    pictures = _pass(node, spool, label="qwen4")

    await _steps(pictures, 0.0)
    assert _revisions(spool) == [], "announced picture by picture: each costs the engine a whole archive"

    await _steps(pictures, 1.0, 2.0, 3.0, 4.0)
    assert _revisions(spool) == [("a", "done", 1, "/docs/.letapis/a")]
    files = _fetched(spool, "a")
    assert files["fig_1.md"] == (
        "## Labels in the document\n\nvolts\n\n## Read by the model\n\nA line chart of volts.\n"
    )
    meta = yaml.safe_load(files["meta.yaml"])
    assert (meta["revision"], meta["task_id"]) == (1, "a")
    assert meta["figures"] == {"1": "text", "2": "text"}
    assert meta["figure_models"] == {"1": "qwen4", "2": "qwen4"}
    assert set(files) == set(before)
    assert {p.name: p.read_bytes() for p in (directory / "result").iterdir()} == before


async def test_a_restart_publishes_or_asks_again(node: Node, spool: SpoolLayout) -> None:
    _result(spool, "a", ["volts"])
    await _steps(_pass(node, spool), 0.0, 1.0, 2.0)
    for kept in spool.pictures.glob("*.json"):
        kept.unlink()  # the result itself says who read the picture

    await _steps(_pass(node, spool), 3.0, 4.0, 5.0)

    assert (len(node.asked), len(_revisions(spool))) == (1, 1)


async def test_a_stuck_pass_holds_back_what_is_described(node: Node, spool: SpoolLayout) -> None:
    _result(spool, "a", ["volts", "amperes"])
    pictures = _pass(node, spool)
    await _steps(pictures, 0.0)
    node.health["in_flight"] = 2

    await _steps(pictures, 1.0, HOUR - 1)
    assert _revisions(spool) == []
    await _steps(pictures, HOUR, HOUR + 1, 3 * HOUR)
    assert [r[2] for r in _revisions(spool)] == [1]
    assert yaml.safe_load(_fetched(spool, "a")["meta.yaml"])["figures"] == {"1": "text", "2": "waiting"}

    node.health["in_flight"] = 0
    await _steps(pictures, 3 * HOUR + 1, 3 * HOUR + 2)
    assert [r[2] for r in _revisions(spool)] == [1, 2]
    assert yaml.safe_load(_fetched(spool, "a")["meta.yaml"])["figures"] == {"1": "text", "2": "text"}


async def test_a_revision_laid_before_a_crash_is_never_announced(node: Node, spool: SpoolLayout) -> None:
    directory = _result(spool, "a", ["volts"])
    await _steps(_pass(node, spool), 0.0, 1.0)
    # What a worker that died between the folder and its event leaves behind.
    spool.events_file.unlink()
    (directory / "announced").unlink()

    await _steps(_pass(node, spool), 2.0, 3.0, 4.0)

    assert _revisions(spool) == [("a", "done", 1, "/docs/.letapis/a")]


async def test_a_picture_nobody_reads_loses_the_words_it_had(node: Node, spool: SpoolLayout) -> None:
    directory = _result(spool, "a", ["volts"], outcome="text")
    old = "## Read by the model\n\nwords of the scan model\n"
    (directory / "result" / "fig_1.md").write_text(old, encoding="utf-8")
    node.status = 400

    await _steps(_pass(node, spool, attempts=1), 0.0, 1.0)

    files = _fetched(spool, "a")
    meta = yaml.safe_load(files["meta.yaml"])
    assert (meta["figures"], meta["figure_models"], files["fig_1.md"]) == ({"1": "error"}, {"1": NAME}, old)


async def test_another_label_reads_nothing_anew(node: Node, spool: SpoolLayout) -> None:
    directory = _result(spool, "a", ["volts"])
    for number, label in enumerate(("one", "two", "three")):
        node.content = f"described by {label}"
        await _steps(_pass(node, spool, label=label), 10.0 * number, 10.0 * number + 1)

    files = _fetched(spool, "a")
    assert "described by three" in files["fig_1.md"]
    assert "described by two" not in files["fig_1.md"]
    assert [r[2] for r in _revisions(spool)] == [1, 2, 3]
    # The last but one stays for an archive being packed; the first for a service rolled back.
    assert sorted(p.name for p in directory.glob("result*")) == ["result", "result.2", "result.3"]


async def test_the_missed_revisions_drown_among_all_events(node: Node, spool: SpoolLayout) -> None:
    spool.append_event({"task_id": "x", "state": "failed", "reason": "crash"})
    _result(spool, "a", ["volts"])
    await _steps(_pass(node, spool), 0.0, 1.0)

    client = TestClient(create_app(Settings(), spool), base_url="http://127.0.0.1")
    every = client.get("/v1/events/missed", params={"after": 0}).json()
    revised = client.get("/v1/events/missed", params={"after": 0, "revisions": "true"}).json()

    assert [e["task_id"] for e in every] == ["x", "a"]
    assert not {"revision", "target_path"} & every[0].keys()
    assert [(e["task_id"], e["revision"], e["target_path"]) for e in revised] == [("a", 1, "/docs/.letapis/a")]


async def test_pictures_wait_and_health_says_nothing(node: Node, spool: SpoolLayout, tmp_path: Path) -> None:
    from letapis_extract.tasks.executor import Executor
    from tests.integration.test_strong_model_pass import _settings

    _result(spool, "a", ["volts", "amperes"])
    settings = _settings(node, label="qwen4")
    executor = Executor(settings, spool, warm_readers=False)
    node.health["in_flight"] = 2
    await executor.pictures.step(0.0)
    executor._write_heartbeat()

    health = TestClient(create_app(settings, spool), base_url="http://127.0.0.1").get("/health").json()

    assert health["pictures"] == {"model": "qwen4", "waiting": 2, "set_aside": 0, "reason": "node_busy"}


async def test_a_result_that_cannot_be_laid_holds_all_the_others(node: Node, spool: SpoolLayout) -> None:
    stray = _result(spool, "stray", ["x"], at=2000.0)
    (stray / "result" / "a-folder").mkdir()  # nothing of ours: neither linked nor copied
    twisted = _result(spool, "twisted", ["y"], at=3000.0)
    (twisted / "result" / "meta.yaml").write_text("figures: [1]\nrevision: x\n", encoding="utf-8")
    _result(spool, "good", ["volts"], at=1000.0)

    await _steps(_pass(node, spool), 0.0, 1.0, 2.0, 3.0)

    assert [r[0] for r in _revisions(spool)] == ["good"]


@pytest.mark.parametrize("missing", ["spec.json", "status.json"])
async def test_a_folder_without_its_papers_stops_the_others(
    node: Node, spool: SpoolLayout, missing: str
) -> None:
    broken = _result(spool, "broken", ["x"], at=2000.0)
    (broken / missing).unlink()
    _result(spool, "good", ["volts"])

    await _steps(_pass(node, spool), 0.0, 1.0)

    assert [r[0] for r in _revisions(spool)] == ["good"]

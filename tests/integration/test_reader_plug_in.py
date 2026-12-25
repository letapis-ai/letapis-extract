"""Plug-in probes: a reader connects by declaration, not by a name in the core.

The sample packages are assembled in
the probe's temp directory as real distributions (module + dist-info with
entry_points.txt) and put on sys.path: the entry points are the real ones,
importlib.metadata finds them itself, no function is substituted.

Tests only set input: config, files in the temp spool, HTTP calls.
"""

from __future__ import annotations

import hashlib
import io
import json
import time
import zipfile
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from letapis_extract.config import load_settings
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
  # The contract's staleness number, not a compressed one: the worker's picture
  # stays current under load, and the stale-picture probe uses age_s=100.
  unhealthy_after_s: 30
  status_tick_s: 30
  heartbeat_max_s: 90
worker:
  concurrency: 2
  max_rss_mb: 2048
"""

GROUP = "letapis_extract.readers"


def make_service(tmp_path: Path, *, embed_executor: bool = True):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        CONFIG_BODY.format(spool=tmp_path / "spool", max_file_bytes=10_000_000),
        encoding="utf-8",
    )
    settings = load_settings(cfg)
    spool = SpoolLayout(tmp_path / "spool")
    app = create_app(settings, spool, embed_executor=embed_executor)
    client = TestClient(app, base_url="http://127.0.0.1")
    client.__enter__()
    return client, spool


def write_heartbeat(
    spool: SpoolLayout, *, readers, unavailable, age_s: float = 0.0
) -> None:
    """Stand in for the worker process: its discovery picture beside the beat.

    ``age_s`` ages the beat: the worker's picture is only current while it is
    fresher than the unhealthy threshold, so a probe can write a stale one as
    input (the file is the carrier, not a substitution).
    """
    from datetime import datetime, timedelta, timezone

    ts = datetime.now(timezone.utc) - timedelta(seconds=age_s)
    payload = {
        "pid": 4242,
        "ts": ts.isoformat(timespec="seconds"),
        "rss_mb": 10.0,
        "readers": readers,
        "spare_readers": [],
        "unavailable_readers": unavailable,
    }
    spool.heartbeat_file.write_text(json.dumps(payload), encoding="utf-8")


def submit_file(client: TestClient, path: Path, *, source_ref: str, reader: str = "auto"):
    data = {
        "schema": "1",
        "source_ref": source_ref,
        "ext": path.suffix,
        "size_bytes": str(path.stat().st_size),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "reader": reader,
        "target_path": f"docs/.letapis/{path.name}",
    }
    with path.open("rb") as handle:
        return client.post(
            "/v1/tasks",
            data=data,
            files={"file": (path.name, handle, "application/octet-stream")},
        )


def wait_event(spool: SpoolLayout, task_id: str, timeout: float = 30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for event in spool.read_events(after_id=0):
            if event.task_id == task_id and event.state in TERMINAL_STATES:
                return event
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} never reached a terminal state")


def read_result(client: TestClient, task_id: str) -> dict:
    response = client.get(f"/v1/tasks/{task_id}/result")
    assert response.status_code == 200, response.text
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        return {
            "markdown": archive.read("index.md").decode("utf-8"),
            "meta": yaml.safe_load(archive.read("meta.yaml").decode("utf-8")),
        }


def read_status(spool: SpoolLayout, task_id: str) -> dict:
    from letapis_extract.spool import TASK_FOLDERS

    for folder in TASK_FOLDERS:
        status = getattr(spool, folder) / task_id / "status.json"
        if status.is_file():
            return json.loads(status.read_text(encoding="utf-8"))
    raise AssertionError(f"no status.json for task {task_id}")


def declare_reader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    dist: str,
    pkg: str,
    entry_name: str,
    module_body: str,
) -> None:
    """Assemble one reader distribution in the temp dir and put it on sys.path.

    The dist-info directory follows the installer's naming: hyphens in the
    distribution name become underscores, the hyphen separates the version only
    (`docling_slim-2.156.0.dist-info` in the service venv) — importlib.metadata
    parses the name up to the first hyphen of the stem, so a hand-made name with
    a hyphen inside would collapse into another distribution.
    """
    package = tmp_path / pkg
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "reader.py").write_text(module_body, encoding="utf-8")
    info = tmp_path / f"{dist.replace('-', '_')}-0.1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {dist}\nVersion: 0.1.0\n", encoding="utf-8"
    )
    (info / "entry_points.txt").write_text(
        f"[{GROUP}]\n{entry_name} = {pkg}.reader:manifest\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))


# The sample reader outside the service: a text format of its own, declared by
# its own entry point. The core must build it from the declaration alone.
SAMPLE_MODULE = '''
from pathlib import Path

from letapis_extract.readers.base import ReaderManifest, ResultFolder


def manifest():
    return ReaderManifest(
        name="sample_reader",
        extensions=[".sample"],
        version=1,
        resource_class="light",
        content_rule="any",
        protocol_version=1,
        requires=[],
        build=build,
    )


def build(**kwargs):
    return SampleReader()


class SampleReader:
    def read(self, path, workdir):
        text = Path(path).read_text(encoding="utf-8")
        return ResultFolder(markdown=f"sample read: {text}")
'''


def test_a_reader_declared_outside_the_service_is_picked_up_and_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    declare_reader(
        tmp_path, monkeypatch,
        dist="plugprobe-sample", pkg="plugprobe_sample_pkg",
        entry_name="sample_reader", module_body=SAMPLE_MODULE,
    )
    client, spool = make_service(tmp_path)
    try:
        source = tmp_path / "note.sample"
        source.write_text("hello sample", encoding="utf-8")
        response = submit_file(client, source, source_ref="docs/note.sample")
        assert response.status_code == 202, response.text
        task_id = response.json()["task_id"]

        event = wait_event(spool, task_id)
        assert event.state.value == "done", (
            f"the sample reader was not used: state={event.state.value} "
            f"reason={event.reason!r}"
        )
        result = read_result(client, task_id)
        assert "sample read: hello sample" in result["markdown"]
        assert result["meta"]["reader"] == "sample_reader"
    finally:
        client.close()


# A reader whose required modules are absent: the service starts, /health names
# it unavailable with the reason, and its extension is refused with the reason.
NEEDS_REQ_MODULE = '''
from letapis_extract.readers.base import ReaderManifest


def manifest():
    return ReaderManifest(
        name="needs_req_reader",
        extensions=[".needsreq"],
        version=1,
        resource_class="light",
        content_rule="any",
        protocol_version=1,
        requires=["plugprobe_missing_dep_xyz"],
        build=lambda **kwargs: None,
    )
'''


def test_a_reader_with_missing_requires_is_unavailable_and_refuses_with_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    declare_reader(
        tmp_path, monkeypatch,
        dist="plugprobe-needsreq", pkg="plugprobe_needsreq_pkg",
        entry_name="needs_req_reader", module_body=NEEDS_REQ_MODULE,
    )
    client, spool = make_service(tmp_path)
    try:
        health = client.get("/health")
        assert health.status_code == 200, health.text
        unavailable = health.json().get("unavailable_readers", [])
        entry = next(
            (r for r in unavailable if r.get("name") == "needs_req_reader"), None
        )
        assert entry is not None, f"reader not in unavailable_readers: {unavailable}"
        assert "plugprobe_missing_dep_xyz" in entry.get("reason", ""), entry

        source = tmp_path / "doc.needsreq"
        source.write_text("body", encoding="utf-8")
        response = submit_file(client, source, source_ref="docs/doc.needsreq")
        assert response.status_code == 202, response.text
        task_id = response.json()["task_id"]

        event = wait_event(spool, task_id)
        assert event.state.value == "rejected", (
            f"expected rejected, got {event.state.value}"
        )
        status = read_status(spool, task_id)
        assert status["reason"] == "needs_runtime_unavailable", status
        message = (spool.rejected / task_id / "message.txt")
        if message.is_file():
            assert "plugprobe_missing_dep_xyz" in message.read_text(encoding="utf-8")
    finally:
        client.close()


# A reader whose module cannot be imported at all: the service still starts and
# /health names it unavailable with the reason. Its extensions are unknown (no
# manifest loaded), so routing does not change.
BROKEN_MODULE = '''
import plugprobe_missing_dep_xyz  # noqa: F401 — the probe breaks the import on purpose
'''


def test_a_reader_whose_module_cannot_be_imported_does_not_take_the_service_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    declare_reader(
        tmp_path, monkeypatch,
        dist="plugprobe-broken", pkg="plugprobe_broken_pkg",
        entry_name="broken_reader", module_body=BROKEN_MODULE,
    )
    client, spool = make_service(tmp_path)
    try:
        health = client.get("/health")
        assert health.status_code == 200, health.text
        unavailable = health.json().get("unavailable_readers", [])
        entry = next(
            (r for r in unavailable if r.get("name") == "broken_reader"), None
        )
        assert entry is not None, f"reader not in unavailable_readers: {unavailable}"
        assert "plugprobe_missing_dep_xyz" in entry.get("reason", ""), entry
    finally:
        client.close()


# Two packages declaring the same reader name: the service starts, the first
# declaration wins, the second is unavailable with the reason.
DUP_A_MODULE = '''
from letapis_extract.readers.base import ReaderManifest


def manifest():
    return ReaderManifest(
        name="dup_reader",
        extensions=[".dupa"],
        version=1,
        resource_class="light",
        content_rule="any",
        protocol_version=1,
        requires=[],
        build=lambda **kwargs: None,
    )
'''

DUP_B_MODULE = '''
from letapis_extract.readers.base import ReaderManifest


def manifest():
    return ReaderManifest(
        name="dup_reader",
        extensions=[".dupb"],
        version=1,
        resource_class="light",
        content_rule="any",
        protocol_version=1,
        requires=[],
        build=lambda **kwargs: None,
    )
'''


def test_a_duplicate_reader_name_does_not_take_the_service_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    declare_reader(
        tmp_path, monkeypatch,
        dist="plugprobe-dupa", pkg="plugprobe_dupa_pkg",
        entry_name="dup_a", module_body=DUP_A_MODULE,
    )
    declare_reader(
        tmp_path, monkeypatch,
        dist="plugprobe-dupb", pkg="plugprobe_dupb_pkg",
        entry_name="dup_b", module_body=DUP_B_MODULE,
    )
    client, spool = make_service(tmp_path)
    try:
        health = client.get("/health")
        assert health.status_code == 200, health.text
        unavailable = health.json().get("unavailable_readers", [])
        entry = next(
            (r for r in unavailable if r.get("name") == "dup_reader"), None
        )
        assert entry is not None, f"duplicate not reported: {unavailable}"
        assert "duplicate" in entry.get("reason", "").lower(), entry
    finally:
        client.close()


# A reader speaking another protocol version: the service starts, that reader
# is unavailable with its reason named, and the rest keeps working.
OLD_PROTO_MODULE = '''
from letapis_extract.readers.base import ReaderManifest


def manifest():
    return ReaderManifest(
        name="old_proto_reader",
        extensions=[".oldproto"],
        version=1,
        resource_class="light",
        content_rule="any",
        protocol_version=99,
        requires=[],
        build=lambda **kwargs: None,
    )
'''


def test_a_reader_with_a_foreign_protocol_version_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    declare_reader(
        tmp_path, monkeypatch,
        dist="plugprobe-oldproto", pkg="plugprobe_oldproto_pkg",
        entry_name="old_proto_reader", module_body=OLD_PROTO_MODULE,
    )
    client, spool = make_service(tmp_path)
    try:
        health = client.get("/health")
        assert health.status_code == 200, health.text
        unavailable = health.json().get("unavailable_readers", [])
        entry = next(
            (r for r in unavailable if r.get("name") == "old_proto_reader"), None
        )
        assert entry is not None, f"reader not in unavailable_readers: {unavailable}"
        assert "protocol" in entry.get("reason", "").lower(), entry

        source = tmp_path / "doc.oldproto"
        source.write_text("body", encoding="utf-8")
        response = submit_file(client, source, source_ref="docs/doc.oldproto")
        assert response.status_code == 202, response.text
        task_id = response.json()["task_id"]
        event = wait_event(spool, task_id)
        assert event.state.value == "rejected", f"got {event.state.value}"
        status = read_status(spool, task_id)
        assert status["reason"] == "needs_runtime_unavailable", status
    finally:
        client.close()


# --- a bad declaration must not take the service down --------------------------

C1_EMPTY_MODULE = '''
from letapis_extract.readers.base import ReaderManifest


def manifest():
    return ReaderManifest(
        name="c1_empty_reader", extensions=[], version=1,
        resource_class="light", content_rule="any", protocol_version=1,
        build=lambda **kwargs: None,
    )
'''

C1_NODOT_MODULE = '''
from letapis_extract.readers.base import ReaderManifest


def manifest():
    return ReaderManifest(
        name="c1_nodot_reader", extensions=["nodot"], version=1,
        resource_class="light", content_rule="any", protocol_version=1,
        build=lambda **kwargs: None,
    )
'''


def test_a_bad_extension_declaration_does_not_take_the_service_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An external package declares a reader with no extensions and another with
    # an extension that has no dot. Neither may stop the service or the others.
    declare_reader(
        tmp_path, monkeypatch,
        dist="c1-empty", pkg="plugprobe_c1_empty_pkg",
        entry_name="c1_empty", module_body=C1_EMPTY_MODULE,
    )
    declare_reader(
        tmp_path, monkeypatch,
        dist="c1-nodot", pkg="plugprobe_c1_nodot_pkg",
        entry_name="c1_nodot", module_body=C1_NODOT_MODULE,
    )
    client, spool = make_service(tmp_path)
    try:
        health = client.get("/health")
        assert health.status_code == 200, health.text
        unavailable = health.json().get("unavailable_readers", [])
        names = {r.get("name") for r in unavailable}
        assert "c1_empty_reader" in names, f"empty extensions not refused: {unavailable}"
        assert "c1_nodot_reader" in names, f"dotless extension not refused: {unavailable}"
    finally:
        client.close()


# --- "available" must mean "works" ---------------------------------------------

# A dependency that IS on the path (find_spec passes) but raises when imported.
C2_BROKEN_DEP = "raise ImportError('broken binary: cannot open shared object file')\n"

C2_READER_MODULE = '''
from letapis_extract.readers.base import ReaderManifest, ResultFolder


def manifest():
    return ReaderManifest(
        name="c2_reader", extensions=[".c2ext"], version=1,
        resource_class="light", content_rule="any", protocol_version=1,
        requires=["plugprobe_broken_dep_c2"], build=build,
    )


def build(**kwargs):
    return C2Reader()


class C2Reader:
    def read(self, path, workdir):
        # Naive reader: lets the ImportError escape, like a third-party one might.
        import plugprobe_broken_dep_c2  # noqa: F401
        return ResultFolder(markdown="never")
'''


def test_a_dependency_that_fails_at_import_is_needs_runtime_not_corrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    declare_reader(
        tmp_path, monkeypatch,
        dist="c2-reader", pkg="plugprobe_c2_pkg",
        entry_name="c2_reader", module_body=C2_READER_MODULE,
    )
    # The dependency module exists (find_spec passes) but raises on import.
    (tmp_path / "plugprobe_broken_dep_c2.py").write_text(C2_BROKEN_DEP, encoding="utf-8")
    client, spool = make_service(tmp_path)
    try:
        source = tmp_path / "doc.c2ext"
        source.write_text("body", encoding="utf-8")
        response = submit_file(client, source, source_ref="docs/doc.c2ext")
        assert response.status_code == 202, response.text
        task_id = response.json()["task_id"]
        event = wait_event(spool, task_id)
        assert event.state.value == "rejected", (
            f"expected rejected, got {event.state.value} reason={event.reason!r}"
        )
        status = read_status(spool, task_id)
        assert status["reason"] == "needs_runtime_unavailable", status
    finally:
        client.close()


C3_READER_MODULE = '''
from letapis_extract.readers.base import ReaderManifest


def manifest():
    return ReaderManifest(
        name="c3_reader", extensions=[".c3ext"], version=1,
        resource_class="light", content_rule="any", protocol_version=1,
        requires=[], build=bad_build,
    )


def bad_build(**kwargs):
    raise RuntimeError("factory is broken")
'''


def test_a_reader_whose_factory_fails_is_unavailable_at_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The factory is called at discovery, so a reader that cannot be built is
    # unavailable from the start — not a surprise at the first task.
    declare_reader(
        tmp_path, monkeypatch,
        dist="c3-reader", pkg="plugprobe_c3_pkg",
        entry_name="c3_reader", module_body=C3_READER_MODULE,
    )
    client, spool = make_service(tmp_path)
    try:
        health = client.get("/health")
        assert health.status_code == 200, health.text
        unavailable = health.json().get("unavailable_readers", [])
        entry = next((r for r in unavailable if r.get("name") == "c3_reader"), None)
        assert entry is not None, f"factory failure not caught at discovery: {unavailable}"
    finally:
        client.close()


C5_READER_MODULE = '''
from letapis_extract.readers.base import ReaderManifest


def manifest():
    return ReaderManifest(
        name="c5_reader", extensions=[".c5ext"], version=1,
        resource_class="light", content_rule="any", protocol_version=1,
        requires=["plugprobe_missing_c5"], build=lambda **kwargs: None,
    )
'''


def test_dedup_uses_the_worker_picture_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # serve does not know c5_reader (its require is missing), but the worker read
    # a file with it (DONE, version 1). A repeat POST must dedup to 409, using the
    # worker's picture — serve's own map does not carry that reader's version.
    declare_reader(
        tmp_path, monkeypatch,
        dist="c5-reader", pkg="plugprobe_c5_pkg",
        entry_name="c5_reader", module_body=C5_READER_MODULE,
    )
    client, spool = make_service(tmp_path, embed_executor=False)
    try:
        task_id = "c5done0000000001"
        source = tmp_path / "doc.c5ext"
        source.write_text("body", encoding="utf-8")
        sha = hashlib.sha256(source.read_bytes()).hexdigest()
        done = spool.outbox / task_id
        (done / "result").mkdir(parents=True)
        (done / "result" / "index.md").write_text("x", encoding="utf-8")
        (done / "spec.json").write_text(json.dumps({
            "schema": 1, "task_id": task_id, "source_ref": "docs/doc.c5ext",
            "ext": ".c5ext", "size_bytes": source.stat().st_size, "sha256": sha,
            "reader": "auto", "target_path": "docs/.letapis/doc.c5ext",
        }), encoding="utf-8")
        (done / "status.json").write_text(json.dumps({
            "state": "done", "reason": "", "reader": "c5_reader",
            "reader_version": 1, "duration_s": 0.1,
        }), encoding="utf-8")
        write_heartbeat(
            spool,
            readers=[{"name": "c5_reader", "version": 1, "extensions": [".c5ext"]}],
            unavailable=[],
        )
        response = submit_file(client, source, source_ref="docs/doc.c5ext")
        assert response.status_code == 409, (
            f"expected 409 dedup via the worker picture, got {response.status_code}"
        )
    finally:
        client.close()

"""Pictures inside documents become fig_N with text.

docling_office reads the docx text; the office reader hands the embedded picture
to a .png reader (resolved by routing, without knowing its name) and fig_N.md
carries that reader's text.

The pictures reader is a STUB declared through an entry point, and the probe's
config pins .png routing to it: the probe tests the second-pass mechanism
(docling_office real, picture reader stub) and stays in the `not model` set —
it neither requires nor loads the model. The real model path is covered by the
`model`-marked probes in test_reader_pictures.py.

The docx fixture is built by the probe (python-docx) around an image DRAWN by
the probe — never copied from real files.
"""

from __future__ import annotations

import hashlib
import io
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from letapis_extract.config import load_settings
from letapis_extract.server import create_app
from letapis_extract.spool import SpoolLayout
from letapis_extract.tasks.models import TERMINAL_STATES

STUB_TEXT = "STUB FIGURE TEXT 777"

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
  unhealthy_after_s: 1
  status_tick_s: 30
  heartbeat_max_s: 90
worker:
  concurrency: 1
  max_rss_mb: 4096
readers:
  # The second pass is pinned to the stub .png reader: the probe does not
  # depend on whether the real pictures reader is installed, and never loads
  # its model. The override replaces the .png entry wholesale.
  routing:
    ".png":
      - reader: stub_fig_png
        when: any
"""

# A stub pictures reader for .png: it stands in for the real one (same
# resource class, same routing role) and answers with fixed text, so the probe
# proves the mechanism without the model.
STUB_PNG_MODULE = '''
from letapis_extract.readers.base import ReaderManifest, ResultFolder


def manifest():
    return ReaderManifest(
        name="stub_fig_png", extensions=[".png"], version=1,
        resource_class="heavy_vlm", content_rule="any", protocol_version=1,
        requires=[], build=build,
    )


def build(**kwargs):
    return StubFigPng()


class StubFigPng:
    def read(self, path, workdir):
        return ResultFolder(markdown="STUB FIGURE TEXT 777")
'''


def _declare_stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    group = "letapis_extract.readers"
    pkg = tmp_path / "stub_fig_png_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "reader.py").write_text(STUB_PNG_MODULE, encoding="utf-8")
    info = tmp_path / "stub_fig_png-0.1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: stub-fig-png\nVersion: 0.1.0\n", encoding="utf-8"
    )
    (info / "entry_points.txt").write_text(
        f"[{group}]\nstub_fig_png = stub_fig_png_pkg.reader:manifest\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))


def make_service(tmp_path: Path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        CONFIG_BODY.format(spool=tmp_path / "spool", max_file_bytes=10_000_000),
        encoding="utf-8",
    )
    settings = load_settings(cfg)
    spool = SpoolLayout(tmp_path / "spool")
    app = create_app(settings, spool, embed_executor=True)
    client = TestClient(app, base_url="http://127.0.0.1")
    client.__enter__()
    return client, spool


def submit_file(client: TestClient, path: Path, *, source_ref: str):
    data = {
        "schema": "1",
        "source_ref": source_ref,
        "ext": path.suffix,
        "size_bytes": str(path.stat().st_size),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "reader": "auto",
        "target_path": f"docs/.letapis/{path.name}",
    }
    with path.open("rb") as handle:
        return client.post(
            "/v1/tasks",
            data=data,
            files={"file": (path.name, handle, "application/octet-stream")},
            timeout=120,
        )


def wait_event(spool: SpoolLayout, task_id: str, timeout: float = 120.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for event in spool.read_events(after_id=0):
            if event.task_id == task_id and event.state in TERMINAL_STATES:
                return event
        time.sleep(0.1)
    raise AssertionError(f"task {task_id} never reached a terminal state")


def _docx_with_picture(tmp_path: Path) -> Path:
    from docx import Document
    from docx.shared import Inches
    from PIL import Image, ImageDraw

    img = tmp_path / "embedded.png"
    im = Image.new("RGB", (800, 240), "white")
    ImageDraw.Draw(im).text((30, 100), "DOC EMBEDDED 777", fill="black")
    im.save(img)

    doc = Document()
    doc.add_paragraph("Text around the picture.")
    doc.add_picture(str(img), width=Inches(3))
    out = tmp_path / "with_picture.docx"
    doc.save(out)
    return out


def test_picture_inside_docx_becomes_fig_with_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _declare_stub(tmp_path, monkeypatch)
    docx = _docx_with_picture(tmp_path)
    client, spool = make_service(tmp_path)
    try:
        response = submit_file(client, docx, source_ref="docs/with_picture.docx")
        assert response.status_code == 202, response.text
        task_id = response.json()["task_id"]
        event = wait_event(spool, task_id)
        assert event.state.value == "done", (
            f"docx with a picture: {event.state.value} reason={event.reason!r}"
        )

        result = client.get(f"/v1/tasks/{task_id}/result")
        assert result.status_code == 200, result.text
        with zipfile.ZipFile(io.BytesIO(result.content)) as archive:
            names = archive.namelist()
            fig_pngs = [n for n in names if n.startswith("fig_") and n.endswith(".png")]
            fig_mds = [n for n in names if n.startswith("fig_") and n.endswith(".md")]
            assert fig_pngs, f"the embedded picture was not extracted: {names}"
            assert fig_mds, f"fig_N.png without fig_N.md: {names}"
            md = archive.read(fig_mds[0]).decode("utf-8")
            # The text must come from the reader found by .png routing — the
            # stub's fixed string proves it, an OCR result would not.
            assert STUB_TEXT in md, (
                f"fig_N.md does not carry the routed reader's text: {md!r}"
            )
    finally:
        client.close()
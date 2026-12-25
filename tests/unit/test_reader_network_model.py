"""The picture readers call a model server over the network.

The defects these catch: the manifests demand a local MLX runtime, so on Linux
both readers are unavailable and pictures and scans go unread; a reader ignores
the configured server address and would load weights into the worker process;
a dead server surfaces as a corrupt or blank file (a final refusal the engine
never retries) instead of needs_runtime_unavailable; the worker's memory
shield has no model peak to measure — no weights load in this process.

No model and no weights anywhere: an unreachable-port probe, converter and
scan-reader seams, stub readers.
"""

from __future__ import annotations

import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

# Port 1 on loopback: nothing listens there, the connect is refused at once.
UNREACHABLE_URL = "http://127.0.0.1:1/v1/chat/completions"


class _CapturingHandler(BaseHTTPRequestHandler):
    """A fake OpenAI-compatible server: records request bodies, answers anything.

    No model and no weights: the probe asserts what leaves the reader, and the
    answer may be junk — a conversion that fails on the fake text is still a
    request the assertion has already seen.
    """

    captures: list[dict] = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("content-length", 0))
        try:
            type(self).captures.append(json.loads(self.rfile.read(length)))
        except ValueError:
            type(self).captures.append({"_raw": True})
        reply = json.dumps({
            "id": "fake", "object": "chat.completion",
            "choices": [{"index": 0,
                         "message": {"role": "assistant", "content": "fake"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, fmt, *args):  # silence the request log
        pass


@pytest.fixture
def fake_model_server():
    """(url, captures): a live loopback server for one test's lifetime."""
    from letapis_extract.readers import pictures

    _CapturingHandler.captures = []
    pictures._CONVERTERS.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _CapturingHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}/v1/chat/completions", _CapturingHandler.captures
    finally:
        server.shutdown()
        server.server_close()
        pictures._CONVERTERS.clear()


def _png_file(tmp_path: Path, name: str = "x.png", side: int = 64) -> Path:
    from PIL import Image

    path = tmp_path / name
    Image.new("RGB", (side, side), "white").save(path, "PNG")
    return path


# --- the declaration demands no local runtime ----------------------------------


def test_picture_readers_do_not_require_a_local_runtime() -> None:
    # The defect: requires names mlx_vlm, so a Linux image without it marks
    # both readers unavailable and no picture or scan is ever read.
    from letapis_extract.readers import pdf, pictures

    assert "mlx_vlm" not in pictures.manifest().requires
    assert "mlx_vlm" not in pdf.manifest().requires


# --- a dead server is a transient refusal, never a file fault ------------------


def test_unreachable_model_server_is_transient_refusal_not_file_fault(
    tmp_path: Path,
) -> None:
    # The defect: without the pre-check a dead server turns into empty content
    # (no_text — final, never retried) or a wrong corrupt_input.
    from letapis_extract.readers.base import Refusal
    from letapis_extract.readers.pictures import build_reader

    reader = build_reader(max_file_bytes=10_000_000, model_url=UNREACHABLE_URL)
    outcome = reader.read(_png_file(tmp_path), tmp_path)
    assert isinstance(outcome, Refusal), outcome
    assert outcome.code == "needs_runtime_unavailable"
    assert "127.0.0.1:1" in outcome.message or "unreachable" in outcome.message.lower()


def test_without_a_configured_server_the_reader_names_what_is_missing(
    tmp_path: Path,
) -> None:
    # The defect: with the model gone from the process, an unset address must be
    # a named refusal pointing at the config key, not a crash or a silent read.
    from letapis_extract.readers.base import Refusal
    from letapis_extract.readers.pictures import build_reader

    reader = build_reader(max_file_bytes=10_000_000, model_url="")
    outcome = reader.read(_png_file(tmp_path), tmp_path)
    assert isinstance(outcome, Refusal), outcome
    assert outcome.code == "needs_runtime_unavailable"
    assert "model" in outcome.message.lower()


# --- the address lives in settings and reaches the built readers ---------------


def test_the_vlm_call_timeout_leaves_room_under_the_read_deadline() -> None:
    # The defect: one HTTP call may outlive the read deadline it serves — a slow
    # server then burns the whole read (worker stops) instead of answering with
    # a transient refusal while the retry round can still pick the file up. The
    # per-call timeout must stay clearly below heavy_read_timeout_s.
    from letapis_extract.config import LimitsConfig
    from letapis_extract.readers import pictures

    assert pictures.VLM_CALL_TIMEOUT_S < LimitsConfig().heavy_read_timeout_s


def test_model_server_url_lives_in_settings() -> None:
    from letapis_extract.config import Settings, _env_overrides

    assert Settings().model.url == ""
    overrides = _env_overrides({"LETAPIS_EXTRACT_MODEL__URL": "http://model-host:8000/v1/chat/completions"})
    assert overrides == {"model": {"url": "http://model-host:8000/v1/chat/completions"}}
    settings = Settings.model_validate({"model": {"url": "http://model-host:8000/v1/chat/completions"}})
    assert settings.model.url == "http://model-host:8000/v1/chat/completions"


def test_the_executor_builds_readers_with_the_configured_server(
    tmp_path: Path,
) -> None:
    # Glue probe: the number from settings travels to the reader the service builds.
    from letapis_extract.config import Settings
    from letapis_extract.readers.base import Refusal
    from letapis_extract.spool import SpoolLayout
    from letapis_extract.tasks.executor import Executor

    settings = Settings()
    settings.model.url = UNREACHABLE_URL
    executor = Executor(settings, SpoolLayout(tmp_path / "spool"))
    reader = executor._build_reader("pictures")
    outcome = reader.read(_png_file(tmp_path, "y.png"), tmp_path)
    assert isinstance(outcome, Refusal), outcome
    assert outcome.code == "needs_runtime_unavailable"


# --- the pdf reader: layers never touch the server, scans use the address ------


def test_layer_pages_never_touch_the_model_server(tmp_path: Path) -> None:
    # The defect this guards: a pre-check placed in the wrong layer would refuse
    # a text-layer file just because the server is down.
    from letapis_extract.readers.base import Refusal, ResultFolder
    from letapis_extract.readers.pdf import build_reader
    from tests.pdf_make import build_pdf

    class StdStub:
        def convert(self, path, page_range):
            class Doc:
                pictures: list = []

                def export_to_markdown(_self, **_) -> str:
                    return "LAYER text"

            class Result:
                document = Doc()

            return Result()

    class ScanRecorder:
        def __init__(self) -> None:
            self.calls: list[Path] = []

        def read(self, path: Path, workdir: Path) -> ResultFolder:
            self.calls.append(Path(path))
            return ResultFolder(markdown="SCAN")

    scan = ScanRecorder()
    pdf_path = build_pdf(tmp_path / "doc.pdf", "TT", tmp_path)
    reader = build_reader(
        max_file_bytes=10_000_000,
        std_converter_factory=lambda: StdStub(),
        scan_reader=scan,
        model_url=UNREACHABLE_URL,
    )
    outcome = reader.read(pdf_path, tmp_path)
    assert isinstance(outcome, ResultFolder), outcome
    assert not isinstance(outcome, Refusal)
    assert outcome.markdown == "LAYER text"
    assert scan.calls == []


def test_scan_page_goes_to_the_configured_server_and_refuses_when_dead(
    tmp_path: Path,
) -> None:
    # End-to-end wiring: a scan-only file through the real pictures reader built
    # with the configured (dead) address — transient refusal, not a file fault.
    from letapis_extract.readers.base import Refusal
    from letapis_extract.readers.pdf import build_reader
    from tests.pdf_make import build_pdf

    class StdStub:
        def convert(self, path, page_range):
            raise AssertionError("a scan page must not reach the standard pipeline")

    pdf_path = build_pdf(tmp_path / "doc.pdf", "S", tmp_path)
    reader = build_reader(
        max_file_bytes=10_000_000,
        std_converter_factory=lambda: StdStub(),
        scan_reader=None,
        model_url=UNREACHABLE_URL,
    )
    outcome = reader.read(pdf_path, tmp_path)
    assert isinstance(outcome, Refusal), outcome
    assert outcome.code == "needs_runtime_unavailable"


# --- the served model name: the request must carry what the server knows -------


def test_the_configured_model_name_is_a_setting_next_to_the_url() -> None:
    # The defect this catches: a server serving the model under an alias
    # answers 404 to the preset's repository id — the served name must be a
    # config key beside the url, and an empty one keeps the preset's name.
    from letapis_extract.config import Settings, _env_overrides

    assert Settings().model.name == ""
    overrides = _env_overrides({"LETAPIS_EXTRACT_MODEL__NAME": "served-alias"})
    assert overrides == {"model": {"name": "served-alias"}}
    settings = Settings.model_validate({"model": {"name": "served-alias"}})
    assert settings.model.name == "served-alias"


def test_the_picture_reader_sends_the_configured_name_as_the_requests_model(
    tmp_path: Path, fake_model_server
) -> None:
    # The defect this catches: with no name in the request a server knowing the
    # model only under its alias refuses every picture (HTTP 404, a transient
    # refusal that never heals); the configured name must ride the body.
    from letapis_extract.readers.pictures import build_reader

    url, captures = fake_model_server
    reader = build_reader(
        max_file_bytes=10_000_000, model_url=url, model_name="served-alias"
    )
    reader.read(_png_file(tmp_path), tmp_path)  # the outcome is not the subject
    assert captures, "the reader never reached the server"
    assert captures[-1].get("model") == "served-alias", captures[-1]


def test_an_empty_model_name_keeps_the_preset_repository_id(
    tmp_path: Path, fake_model_server
) -> None:
    # Guard of the neighbouring case the fix could break: with no name
    # configured the request must still carry the preset's own repository id —
    # the servers that answer to it (mlx_vlm.server on the Mac) keep working.
    from letapis_extract.readers import pictures
    from letapis_extract.readers.pictures import build_reader

    url, captures = fake_model_server
    reader = build_reader(max_file_bytes=10_000_000, model_url=url)
    reader.read(_png_file(tmp_path), tmp_path)
    assert captures, "the reader never reached the server"
    assert captures[-1].get("model") == pictures.MODEL_REPO, captures[-1]


def test_a_scanned_page_carries_the_configured_name_to_the_server(
    tmp_path: Path, fake_model_server
) -> None:
    # The defect this catches: the pdf reader builds its own pictures reader
    # for scan pages — a name dropped in that hand-off would 404 every scan
    # while plain pictures still worked.
    from letapis_extract.readers.pdf import build_reader
    from tests.pdf_make import build_pdf

    url, captures = fake_model_server

    class StdStub:
        def convert(self, path, page_range):
            raise AssertionError("a scan page must not reach the standard pipeline")

    pdf_path = build_pdf(tmp_path / "doc.pdf", "S", tmp_path)
    reader = build_reader(
        max_file_bytes=10_000_000,
        std_converter_factory=lambda: StdStub(),
        scan_reader=None,
        model_url=url,
        model_name="served-alias",
    )
    reader.read(pdf_path, tmp_path)
    assert captures, "the scan never reached the server"
    assert captures[-1].get("model") == "served-alias", captures[-1]


def test_the_executor_builds_readers_with_the_configured_name(
    tmp_path: Path, fake_model_server
) -> None:
    # Glue probe: the name from settings travels through the executor's build
    # call to the reader that goes on the wire.
    from letapis_extract.config import Settings
    from letapis_extract.spool import SpoolLayout
    from letapis_extract.tasks.executor import Executor

    url, captures = fake_model_server
    settings = Settings()
    settings.model.url = url
    settings.model.name = "served-alias"
    executor = Executor(settings, SpoolLayout(tmp_path / "spool"))
    reader = executor._build_reader("pictures")
    reader.read(_png_file(tmp_path, "z.png"), tmp_path)
    assert captures, "the reader built by the executor never reached the server"
    assert captures[-1].get("model") == "served-alias", captures[-1]
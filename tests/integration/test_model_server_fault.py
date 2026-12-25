"""A model server failing mid-read must not become a final file refusal.

The fake speaks the OpenAI-compatible contract the reader sends over: a good
answer first, then the scripted failure (500). Docling does not raise on a dead
server — the page comes back empty with an inference error attached — so before
the fix that emptiness read as «nothing on the picture» (no_text, a final
refusal the engine never retries). The reader must tell "the model did not
answer" from "the page is empty": transient needs_runtime_unavailable for the
fault, no_text only when a healthy server returned an empty reading.

No weights and no external server: a stdlib http.server on an ephemeral port,
started and torn down by the probe itself.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from letapis_extract.readers.base import Refusal, ResultFolder


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:  # keep the test output quiet
        pass

    def do_POST(self) -> None:
        state = self.server.fault_server
        with state.lock:
            state.requests += 1
            number = state.requests
        length = int(self.headers.get("Content-Length", 0))
        if length:
            self.rfile.read(length)
        if number >= state.fail_from:
            body = b'{"error": {"message": "model server exploded"}}'
            self.send_response(state.status)
        else:
            body = json.dumps(
                {
                    "id": "chatcmpl-fake",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": state.finish_reason,
                            "message": {"role": "assistant", "content": state.content},
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 3,
                        "completion_tokens": 4,
                        "total_tokens": 7,
                    },
                }
            ).encode()
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# A valid DocLang page — the format the granite v2 preset parses (the response
# must carry a <doclang> fragment; a plain sentence reads as «no <doclang> XML
# fragment found», docling vlm_pipeline._extract_doclang_fragment).
_DOCLANG_PAGE = "<doclang><text>fake model text</text></doclang>"


@contextmanager
def fake_model_server(fail_from: int, content: str = _DOCLANG_PAGE, status: int = 500,
                      finish_reason: str = "stop"):
    """An OpenAI-compatible server that answers 500 from request number fail_from on.

    Persistent, not one-shot: the transport retries a 500 (observed: a second
    conversion made two requests and a single 500 was retried into success), so
    a one-shot failure would test the retry, not the reader.
    """
    state = SimpleNamespace(requests=0, lock=threading.Lock(), fail_from=fail_from, content=content,
                            status=status, finish_reason=finish_reason)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    httpd.fault_server = state
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}/v1/chat/completions", state
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
        httpd.server_close()


def _png_file(tmp_path: Path, name: str, side: int) -> Path:
    from PIL import Image

    path = tmp_path / name
    Image.new("RGB", (side, side), "white").save(path, "PNG")
    return path


def _reader(url: str):
    from letapis_extract.readers.pictures import build_reader

    return build_reader(max_file_bytes=10_000_000, model_url=url)


def test_a_server_that_fails_mid_read_is_transient_not_a_final_refusal(
    tmp_path: Path,
) -> None:
    # The defect: the second read meets a 500, docling hands back an empty
    # picture, and the reader answers no_text — final, never retried, although
    # the file is whole and the server would read it once it is back.
    with fake_model_server(fail_from=2) as (url, state):
        reader = _reader(url)
        first = reader.read(_png_file(tmp_path, "a.png", 64), tmp_path)
        assert isinstance(first, ResultFolder), f"first read must succeed: {first!r}"
        assert "fake model text" in first.markdown

        second = reader.read(_png_file(tmp_path, "b.png", 96), tmp_path)
        assert isinstance(second, Refusal), second
        assert second.code == "needs_runtime_unavailable", second
        assert state.requests >= 2


def test_a_truncated_image_is_corrupt_input_not_no_text(tmp_path: Path) -> None:
    # The defect the fix must not create: with raises_on_error=False a file
    # docling cannot decode comes back as a result without a document and
    # without an inference error — mapping that to no_text blames a blank
    # picture for a corrupt file, a final refusal the engine never retries.
    with fake_model_server(fail_from=99) as (url, _state):
        reader = _reader(url)
        bad = tmp_path / "bad.png"
        bad.write_bytes(b"\x89PNG\r\n\x1a\n" + b"junk" * 8)
        outcome = reader.read(bad, tmp_path)
        assert isinstance(outcome, Refusal), outcome
        assert outcome.code == "corrupt_input", outcome


def test_a_wellformed_empty_reading_stays_no_text(tmp_path: Path) -> None:
    # Guard for the fix above: mapping server failures to a transient refusal
    # must not swallow a genuinely blank picture. A blank page reads as a
    # WELL-FORMED but empty <doclang> document — that stays no_text. (An empty
    # HTTP body is the other story: docling calls it a missing fragment, an
    # INFERENCE_FAILURE, and the transient refusal above owns it — the model
    # did not answer.) The model-marked probe that allows no_text is skipped
    # without weights, so this guard lives here.
    with fake_model_server(fail_from=99, content="<doclang></doclang>") as (url, _state):
        reader = _reader(url)
        outcome = reader.read(_png_file(tmp_path, "blank.png", 64), tmp_path)
        assert isinstance(outcome, Refusal), outcome
        assert outcome.code == "no_text", outcome

def _layer_and_one_scan(url: str, tmp_path: Path):
    from letapis_extract.readers.pdf import build_reader
    from tests.unit.test_reader_pdf import StdStub, _pdf

    reader = build_reader(max_file_bytes=10_000_000, std_converter_factory=StdStub,
                          scan_reader=_reader(url))
    return reader.read(_pdf(tmp_path, "TS"), tmp_path)


def test_a_model_name_the_server_does_not_know_refuses_a_file_with_a_layer(tmp_path: Path) -> None:
    with fake_model_server(fail_from=1, status=404) as (url, _):
        result = _layer_and_one_scan(url, tmp_path)

    assert isinstance(result, Refusal), result
    assert result.code == "needs_runtime_unavailable"


def test_an_answer_cut_off_by_length_costs_the_page_and_says_so(tmp_path: Path) -> None:
    with fake_model_server(fail_from=99, finish_reason="length") as (url, state):
        result = _layer_and_one_scan(url, tmp_path)

    assert isinstance(result, ResultFolder), result
    assert result.pages_unread == {2: "output_incomplete"}
    assert "page 2 was not read: the model's answer was cut off" in result.markdown
    assert state.requests == 1, "the same answer would come again"

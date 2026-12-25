"""What `letapis-extract check` answers to one /health payload."""

from __future__ import annotations

import pytest

READERS = [{"name": "docling_office", "extensions": [".docx", ".xlsx"], "version": 4}]


@pytest.mark.parametrize("state", ["ok", "busy"])
def test_a_service_that_reads_a_file_is_called_unfit(state: str) -> None:
    from letapis_extract.check import verdict

    fit, why = verdict({"state": state, "readers": READERS})
    assert fit and ".docx" in why


def test_one_broken_format_passes_for_a_service_that_is_down_or_is_kept_silent() -> None:
    from letapis_extract.check import verdict

    fit, why = verdict({"state": "busy", "readers": READERS, "unavailable_readers": [
        {"name": "alpha", "reason": "warm failed: no licence", "extensions": [".pdf"]},
        {"name": "pdf", "reason": "requires module not installed: cv2", "extensions": []}]})
    assert fit and ".docx" in why and ".pdf (alpha: warm failed" in why and "cv2" not in why


def test_a_reader_that_did_not_load_is_kept_silent_while_others_read() -> None:
    from letapis_extract.check import verdict

    # Its manifest is broken, so nobody knows its extensions: only the name can be told.
    fit, why = verdict({"state": "ok", "readers": READERS, "unavailable_readers": [
        {"name": "eml", "reason": "manifest factory failed: ValidationError: 1 error\nresource_class\n  Field required",
         "extensions": []}]})
    assert fit and ".docx" in why
    assert "eml: manifest factory failed" in why and "resource_class" in why and "\n" not in why


def test_a_fall_of_this_noon_passes_for_the_trouble_of_the_evening() -> None:
    from letapis_extract.check import verdict

    _, why = verdict({"state": "unhealthy", "readers": READERS, "worker_process": {
        "running": True, "falls_in_a_row": 0, "last_exit": "left by itself: it holds 2100 MB"}})
    assert "2100" not in why and "beat" in why


@pytest.mark.parametrize(("payload", "reason"), [
    ({"state": "unhealthy", "readers": READERS, "disk_full": "3 MB would be free"}, "3 MB would be free"),
    ({"state": "unhealthy", "readers": READERS,
      "worker_process": {"running": False, "falls_in_a_row": 3, "last_exit": "exit code 1: no module"}},
     "exit code 1: no module"),
    ({"state": "unhealthy", "readers": READERS}, "worker"),
    ({"state": "ok", "readers": []}, "reader"),
    ({"state": "ok", "readers": [], "unavailable_readers": [
        {"name": "alpha", "reason": "module not importable: broken", "extensions": []}]}, "alpha: module not importable"),
    ({"unexpected": 1}, "state"),
])
def test_a_service_that_cannot_read_is_called_fit_or_the_reason_is_not_named(payload: dict, reason: str) -> None:
    from letapis_extract.check import verdict

    fit, why = verdict(payload)
    assert not fit and reason in why


def test_a_proxy_of_the_machine_makes_a_fit_service_unfit(monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from letapis_extract.check import check

    class Health(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"state": "ok", "readers": READERS}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")  # nobody listens there
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    try:
        assert check(f"http://127.0.0.1:{server.server_address[1]}/health")[0]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(("host", "asked"), [
    ("192.0.2.10", "192.0.2.10"), ("0.0.0.0", "127.0.0.1"), ("::", "[::1]"), ("fd00::1", "[fd00::1]"),
])
def test_a_service_on_an_address_of_its_own_is_asked_on_another(host: str, asked: str) -> None:
    from letapis_extract.check import address

    assert address(host, 8101) == f"http://{asked}:8101/health"

"""The deploy readiness gate: HTTP 200 is not readiness.

/health answers 200 always — its payload
carries `state` and the reader list — so a workflow that treats the answer as
proof accepts an old process, a wrong config, or a missing reader as success.
The verdict function decides readiness from the payload alone: state must be
`ok` AND every reader this image ships must be among `readers`. It is
pure data in, verdict out — the gate script the image ships is the same file,
loaded here verbatim by path, so the tested logic is the shipped logic.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

GATE = Path(__file__).resolve().parents[2] / "docker" / "health_gate.py"


def _load_gate():
    spec = importlib.util.spec_from_file_location("health_gate", GATE)
    assert spec is not None and spec.loader is not None, f"cannot load {GATE}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_verdict_accepts_only_state_ok_with_every_reader_the_image_ships():
    gate = _load_gate()
    ok, why = gate.verdict({
        "state": "ok",
        "readers": [
            {"name": "binary_workbook", "version": 1},
            {"name": "djvu", "version": 1},
            {"name": "docling_office", "version": 3},
            {"name": "dwg", "version": 1},
            {"name": "epub", "version": 1},
            {"name": "legacy_office", "version": 1},
            {"name": "legacy_slides", "extensions": [".ppt"], "version": 1},
            {"name": "legacy_word", "version": 1},
            {"name": "mobi", "version": 1},
            {"name": "pictures", "version": 2},
            {"name": "pdf_text", "version": 1},
        ],
        "spare_readers": [{"name": "pdf", "version": 2}],
    })
    assert ok, why
    assert "docling_office" in why and "legacy_office" in why
    assert "pictures" in why and "pdf" in why


def test_verdict_rejects_ok_state_missing_the_heavy_readers():
    """The image ships all twelve readers; a deploy that ends without the heavy
    ones installed a container whose picture, scan and PDF tasks all refuse —
    readiness must not be declared for it."""
    gate = _load_gate()
    ok, why = gate.verdict({
        "state": "ok",
        "readers": [
            {"name": "binary_workbook", "version": 1},
            {"name": "djvu", "version": 1},
            {"name": "docling_office", "version": 3},
            {"name": "epub", "version": 1},
            {"name": "legacy_office", "version": 1},
        ],
    })
    assert not ok
    assert "pictures" in why and "pdf" in why


def test_verdict_rejects_ok_state_missing_a_reader():
    """The server answers 200 with state ok while the office readers this
    deploy exists for are absent — success must not be declared."""
    gate = _load_gate()
    ok, why = gate.verdict({
        "state": "ok",
        "readers": [{"name": "pdf", "version": 1}],
    })
    assert not ok
    assert "legacy_office" in why and "docling_office" in why


def test_verdict_rejects_unhealthy_state_even_with_readers():
    gate = _load_gate()
    ok, why = gate.verdict({
        "state": "unhealthy",
        "readers": [
            {"name": "binary_workbook", "version": 1},
            {"name": "djvu", "version": 1},
            {"name": "docling_office", "version": 3},
            {"name": "epub", "version": 1},
            {"name": "legacy_office", "version": 1},
        ],
    })
    assert not ok
    assert "unhealthy" in why


def test_verdict_rejects_an_empty_payload():
    gate = _load_gate()
    ok, _why = gate.verdict({})
    assert not ok


# --- the weight volume is part of readiness, not of the first read -------------


_HEALTHY_PAYLOAD = {
    "state": "ok",
    "readers": [
        {"name": "djvu", "extensions": [".djvu"], "version": 1},
        {"name": "docling_office", "extensions": [".xlsx"], "version": 3},
        {"name": "dwg", "extensions": [".dwg"], "version": 1},
        {"name": "epub", "extensions": [".epub"], "version": 1},
        {"name": "legacy_office", "extensions": [".xls"], "version": 1},
        {"name": "binary_workbook", "extensions": [".xlsb"], "version": 1},
        {"name": "legacy_slides", "extensions": [".ppt"], "version": 1},
        {"name": "legacy_word", "extensions": [".doc"], "version": 1},
        {"name": "mobi", "extensions": [".mobi"], "version": 1},
        {"name": "pictures", "extensions": [".png"], "version": 2},
        {"name": "pdf_text", "extensions": [".pdf"], "version": 1},
    ],
    "spare_readers": [{"name": "pdf", "extensions": [".pdf"], "version": 2}],
}


def _serve_payload(payload: dict):
    """A loopback server answering /health with the canned payload."""
    import json as _json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = _json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/health"


_PDF_ACTS = {
    "state": "ok",
    "readers": [*_HEALTHY_PAYLOAD["readers"], *_HEALTHY_PAYLOAD["spare_readers"]],
}


def _run_gate(tmp_path, monkeypatch, populated: bool, payload: dict = _PDF_ACTS):
    """Run the shipped gate's main() against the healthy payload with HF_HOME
    pointed at a temp volume — empty, or carrying one cached model."""
    gate = _load_gate()
    hf_home = tmp_path / "hf-cache"
    if populated:
        (hf_home / "hub" / "models--docling-project--docling-models" / "snapshots").mkdir(parents=True)
    monkeypatch.setenv("HF_HOME", str(hf_home))
    server, url = _serve_payload(payload)
    try:
        # main() reads its URL from argv[1], the way the workflow invokes it.
        code = gate.main(["health-gate", str(url)])
    finally:
        server.shutdown()
        server.server_close()
    return code


def test_gate_refuses_a_ready_service_over_an_empty_weight_volume(tmp_path, monkeypatch, capsys):
    """An empty weight volume surfaces only at the first layered-PDF read, as
    needs_runtime_unavailable — while the deploy stands READY. The gate must
    refuse the empty volume with the reason named."""
    code = _run_gate(tmp_path, monkeypatch, populated=False)
    out = capsys.readouterr().out
    assert code != 0, f"gate declared READY over an empty weight volume: {out}"
    assert "NOT READY" in out
    assert "weight" in out.lower()


def test_gate_refuses_a_service_without_weights_nobody_needs(tmp_path, monkeypatch, capsys):
    code = _run_gate(tmp_path, monkeypatch, populated=False, payload=_HEALTHY_PAYLOAD)
    out = capsys.readouterr().out
    assert code == 0, f"the pdf reader is spare, yet its weights were demanded: {out}"


def test_gate_still_accepts_a_populated_weight_volume(tmp_path, monkeypatch, capsys):
    """Guard of the neighbouring case the fix could break: a deploy whose
    volume already carries the weights must stay READY — the check may refuse
    an empty volume, never a filled one."""
    code = _run_gate(tmp_path, monkeypatch, populated=True)
    out = capsys.readouterr().out
    assert code == 0, f"gate refused a populated weight volume: {out}"
    assert "READY" in out
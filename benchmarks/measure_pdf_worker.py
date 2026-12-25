"""Peak memory and time of one worker process reading PDFs.

One process, as the service's worker is: the standard pipeline for the layer pages and
the pictures reader — a call to the model server, not weights in this
process — for the scanned ones. A sampler thread records the process rss every 0.5 s;
the verdict line is the service's own `should_stop` on those numbers. The run stops
itself when the machine reports memory pressure level 4.

Usage:
    uv run python benchmarks/measure_pdf_worker.py --layer PDF [--scan PDF] [--json out.json]
"""

from __future__ import annotations

import argparse
import json
import subprocess
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from letapis_extract.config import Settings
from letapis_extract.readers import pdf as pdf_reader
from letapis_extract.tasks.executor import current_rss_mb, should_stop

STOP_LEVEL = 4


def pressure_level() -> int:
    out = subprocess.run(
        ["sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
        capture_output=True, text=True, check=False,
    ).stdout.strip()
    return int(out) if out.isdigit() else 0


class Sampler(threading.Thread):
    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.peak_rss = 0.0
        self.max_level = 0
        self.stop_flag = threading.Event()

    def run(self) -> None:
        tick = 0
        while not self.stop_flag.is_set():
            self.peak_rss = max(self.peak_rss, current_rss_mb())
            if tick % 4 == 0:
                level = pressure_level()
                self.max_level = max(self.max_level, level)
                if level >= STOP_LEVEL:
                    print(f"STOP: memory pressure level {level}", flush=True)
                    import os
                    os._exit(3)
            tick += 1
            time.sleep(0.5)


def read_file(path: Path, model_url: str, model_name: str = "") -> dict:
    reader = pdf_reader.build_reader(
        max_file_bytes=200_000_000, model_url=model_url, model_name=model_name
    )
    kinds = pdf_reader.page_kinds(path)
    started = time.monotonic()
    with tempfile.TemporaryDirectory() as work:
        result = reader.read(path, Path(work))
    seconds = time.monotonic() - started
    return {
        "file": path.name,
        "pages": len(kinds),
        "layer_pages": sum(kinds),
        "scan_pages": len(kinds) - sum(kinds),
        "seconds": round(seconds, 1),
        "seconds_per_page": round(seconds / max(len(kinds), 1), 2),
        "outcome": type(result).__name__,
        "chars": len(getattr(result, "markdown", "")),
        "code": getattr(result, "code", ""),
        "message": getattr(result, "message", "")[:300],
        "deadline_s": reader.deadline_s(path),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--layer", type=Path, action="append", default=[])
    parser.add_argument("--scan", type=Path, action="append", default=[])
    parser.add_argument("--json", type=Path)
    parser.add_argument(
        "--model-name", default="",
        help="the name the server knows the model under (a vLLM served-model "
             "alias); empty — the preset's repository id goes out",
    )
    args = parser.parse_args()

    settings = Settings()
    # The model server address the scan readings go through — the same
    # env var the integration probes read. Without it --scan measures nothing.
    model_url = os.environ.get("MODEL_SERVER_URL", "")
    if args.scan and not model_url:
        print(
            "--scan reads through the model server: set MODEL_SERVER_URL "
            "(e.g. http://127.0.0.1:8321/v1/chat/completions)",
            file=sys.stderr,
        )
        raise SystemExit(2)
    sampler = Sampler()
    sampler.start()
    report = {"steps": [], "baseline_rss_mb": round(current_rss_mb(), 1)}
    for path in [*args.layer, *args.scan]:
        step = read_file(path, model_url, args.model_name)
        step["rss_peak_mb_so_far"] = round(sampler.peak_rss, 1)
        step["rss_now_mb"] = round(current_rss_mb(), 1)
        step["should_stop_now"] = should_stop(current_rss_mb(), settings)
        step["should_stop_at_peak"] = should_stop(sampler.peak_rss, settings)
        step["max_pressure_level"] = sampler.max_level
        report["steps"].append(step)
        print(json.dumps(step, ensure_ascii=False), flush=True)
    sampler.stop_flag.set()
    report["limits"] = {
        "max_rss_mb": settings.worker.max_rss_mb,
        "model_url": settings.model.url,
        "model_name": args.model_name,
    }
    if args.json:
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()

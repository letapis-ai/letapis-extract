"""Probe the picture/scan/PDF reading cases against a running service.

Builds the case files from the real sources on disk (or reuses the assets
folder), submits each as a task, waits for the final state and records what the
service answered. The verdict table is the protocol's Actual column: expected
and actual side by side, a divergence is a defect, never an edited expectation.

The negative cases name the refusal the reader owes for that input; the
worker maps refusal codes to reason tokens (executor.REFUSAL_REASONS), and
`no_text` travels as itself. The model-down case needs a second service
started with an unreachable model.url — this script only drives one address.

Run (from the service tree):
  uv run --extra dev --with pypdf python benchmarks/probe_picture_cases.py \
      --base http://127.0.0.1:18100 --assets DIR [--figures-pdf PATH] \
      [--scan-gt GT_TXT] [--only NAME] [--strict]

--strict exits 1 when any case diverges from its expectation; without it the
table prints and the run exits 0 (the table is the deliverable).
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[1]
# The corpus lives outside git (rebuilt from the manifest), so a fresh clone or
# a worktree copy may not carry it — the directory is an argument, not a fact.
DEFAULT_LATVIAN = REPO / "data" / "benchmarks" / "latvian"

POLL_S = 3.0
MAX_WAIT_S = 900.0
# One tag per process: every run of the harness writes its own source refs, so a
# re-run never dedups against the previous run's finished tasks.
RUN_TAG = time.strftime("%y%m%d-%H%M%S")


@dataclass
class Case:
    name: str
    path: Path
    expect_state: str  # "done" | "refused"
    expect_reason: str = ""  # the refusal's reason token; empty for done
    min_chars: int = 1
    build: str = ""  # how the asset is made, for the protocol's setup section


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def build_assets(assets: Path, figures_pdf: Path | None,
                 latvian: Path = DEFAULT_LATVIAN) -> dict[str, Path]:
    """Create every case file from real sources; existing files are reused."""
    import pypdfium2 as pdfium
    from PIL import Image

    assets.mkdir(parents=True, exist_ok=True)
    made: dict[str, Path] = {}

    scan_png = latvian / "scans" / "pages" / "page-01.png"
    layered = latvian / "lv_guidelines.pdf"
    for source in (scan_png, layered):
        if not source.exists():
            raise SystemExit(
                f"corpus file missing: {source} — the corpus lives outside git; "
                f"rebuild it (benchmarks/build_pdf_corpus.py) or pass --latvian-dir"
            )

    # The scan itself is used as-is: a real document page with pinned ground truth.
    made["scan_latvian"] = scan_png

    # A picture case: the first page of a figures-carrying PDF, rendered to PNG.
    figure_png = assets / "figure_page.png"
    if not figure_png.exists():
        if figures_pdf is None:
            raise SystemExit("figure case needs --figures-pdf PATH (a PDF with pictures)")
        document = pdfium.PdfDocument(str(figures_pdf))
        try:
            page = document[0]
            try:
                page.render(scale=2.0).to_pil().convert("RGB").save(figure_png, "PNG")
            finally:
                page.close()
        finally:
            document.close()
    made["picture_figure"] = figure_png

    # A mixed PDF: one page with a real text layer, one page that is only a scan.
    mixed = assets / "mixed.pdf"
    if not mixed.exists():
        scan_part = assets / "_scan_part.pdf"
        Image.open(scan_png).convert("RGB").save(scan_part, "PDF")
        document = pdfium.PdfDocument.new()
        try:
            document.import_pages(pdfium.PdfDocument(str(layered)), pages=[0])
            document.import_pages(pdfium.PdfDocument(str(scan_part)))
            document.save(str(mixed))
        finally:
            document.close()
            scan_part.unlink(missing_ok=True)
    made["pdf_mixed"] = mixed

    made["pdf_layered"] = layered
    if figures_pdf is not None:
        made["pdf_figures"] = figures_pdf

    # The negatives: each is an input the reader must refuse with a named reason.
    broken = assets / "broken.pdf"
    if not broken.exists():
        data = layered.read_bytes()
        broken.write_bytes(data[: len(data) // 2])
    made["broken_pdf"] = broken

    encrypted = assets / "encrypted.pdf"
    if not encrypted.exists():
        try:
            from pypdf import PdfReader, PdfWriter
        except ImportError:
            print("pypdf missing — encrypted case not built (run with --with pypdf)")
        else:
            reader = PdfReader(str(layered))
            writer = PdfWriter()
            for page in reader.pages:
                writer.add_page(page)
            writer.encrypt(user_password="probe-secret")
            with encrypted.open("wb") as handle:
                writer.write(handle)
    if encrypted.exists():
        made["encrypted_pdf"] = encrypted

    # A page that is only white: the scan branch reads it, the model finds
    # nothing, the reader owes a no_text refusal.
    blank = assets / "blank_page.pdf"
    if not blank.exists():
        Image.new("RGB", (600, 800), "white").save(blank, "PDF")
    made["blank_pdf"] = blank

    # Over the service limit: refused at the door with 413, before any reading.
    huge = assets / "huge.pdf"
    if not huge.exists() or huge.stat().st_size < 105 * 1024 * 1024:
        with huge.open("wb") as handle:
            handle.truncate(105 * 1024 * 1024)
    made["too_big_pdf"] = huge

    return made


def submit(base: str, case: Case) -> tuple[int, str]:
    path = case.path
    stat = path.stat()
    # The ref carries the run tag: a re-run over the same assets must not collide
    # with the previous run's DONE tasks in the service's dedup (409 already_exists
    # would read as a door refusal and FAIL a healthy service).
    fields = {
        "source_ref": f"picture-probe/{RUN_TAG}/{case.name}",
        "ext": path.suffix.lower(),
        "size_bytes": str(stat.st_size),
        "sha256": sha256_of(path),
        "target_path": f"/corpus/probe/{case.name}{path.suffix.lower()}",
        "schema": "1",
    }
    try:
        with path.open("rb") as handle:
            response = httpx.post(
                f"{base}/v1/tasks",
                data=fields,
                files={"file": (path.name, handle, "application/octet-stream")},
                timeout=300.0,
            )
    except httpx.HTTPError as exc:
        # A server that refuses the body mid-upload (a 413 decided from the
        # header can reset the connection) is a named diagnostic, not a crash.
        return -1, f"transport_error: {type(exc).__name__}: {exc}"
    if response.status_code == 202:
        return 202, response.json()["task_id"]
    return response.status_code, response.text[:200]


def wait_final(base: str, task_id: str) -> dict:
    # The stop is the STATE, not the `final` flag: a transient refusal
    # (needs_runtime_unavailable) is rejected with final=false by contract —
    # waiting for `final` there would wait forever on an answer already given.
    deadline = time.monotonic() + MAX_WAIT_S
    while time.monotonic() < deadline:
        response = httpx.get(f"{base}/v1/tasks/{task_id}", timeout=30.0)
        if response.status_code != 200:
            # The task vanished from the spool or the service misanswers: a
            # diagnostic line, never a KeyError halfway through the table.
            return {"state": "unknown",
                    "reason": f"http {response.status_code}: {response.text[:120]}"}
        status = response.json()
        if "state" not in status:
            return {"state": "unknown", "reason": json.dumps(status)[:150]}
        if status["state"] not in ("accepted", "running"):
            return status
        time.sleep(POLL_S)
    raise SystemExit(f"task {task_id} not settled within {MAX_WAIT_S}s")


def run_case(base: str, case: Case, assets_dir: Path) -> dict:
    started = time.monotonic()
    code, body = submit(base, case)
    record = {"case": case.name, "http": code, "seconds": None,
              "state": "", "reason": "", "chars": 0, "reader": None}
    elapsed = lambda: round(time.monotonic() - started, 1)
    if code == 413:
        record.update(state="rejected", reason="too_big", seconds=elapsed())
        return record
    task_id = body
    if code == 409:
        # Dedup found a task for the same key — its answer IS this case's
        # answer; wait on that task instead of calling it a door refusal.
        try:
            task_id = json.loads(body).get("task_id", "")
        except ValueError:
            task_id = ""
        if not task_id:
            record.update(state="door", reason=body, seconds=elapsed())
            return record
        record["dedup_hit"] = task_id
    elif code != 202:
        record.update(state="door", reason=body, seconds=elapsed())
        return record
    status = wait_final(base, task_id)
    record.update(state=status.get("state", ""), reason=status.get("reason") or "",
                  seconds=elapsed(), reader=status.get("reader"))
    if status.get("state") == "done":
        archive = httpx.get(f"{base}/v1/tasks/{task_id}/result", timeout=120.0).content
        target = assets_dir / case.name
        target.mkdir(parents=True, exist_ok=True)
        text = ""
        with zipfile.ZipFile(io.BytesIO(archive)) as zf:
            zf.extractall(target)
            for name in sorted(zf.namelist()):
                if name.endswith((".md", ".txt")):
                    text += (target / name).read_text(encoding="utf-8", errors="replace")
        record["chars"] = len(text)
        (target / "extracted.md").write_text(text, encoding="utf-8")
    return record


def score_scan(record: dict, gt_path: Path, assets_dir: Path) -> str:
    sys.path.insert(0, str(REPO / "benchmarks"))
    from cer_wer import score_texts

    text = (assets_dir / record["case"] / "extracted.md").read_text(encoding="utf-8")
    score = score_texts(gt_path.read_text(encoding="utf-8"), text)
    return f"CER={score.cer} WER={score.wer}" if score.cer is not None else "gt empty"


def cases_for(assets: dict) -> list[Case]:
    cases = [
        Case("picture_figure", assets["picture_figure"], "done", min_chars=10,
             build="render page 1 of the figures PDF to PNG at scale 2"),
        Case("scan_latvian", assets["scan_latvian"], "done", min_chars=10,
             build="the pinned scan page from data/benchmarks/latvian as-is"),
        Case("pdf_layered", assets["pdf_layered"], "done", min_chars=100,
             build="the pinned 23-page layered control PDF as-is"),
        Case("pdf_mixed", assets["pdf_mixed"], "done", min_chars=10,
             build="page 1 of the layered PDF + the scan page stored as a picture-only page"),
        Case("broken_pdf", assets["broken_pdf"], "refused", expect_reason="corrupt_input",
             build="the layered PDF cut in half"),
        Case("blank_pdf", assets["blank_pdf"], "refused", expect_reason="no_text",
             build="one white page stored as a PDF"),
        Case("too_big_pdf", assets["too_big_pdf"], "refused", expect_reason="too_big",
             build="a 105 MB file, over the 100 MB limit"),
    ]
    if "pdf_figures" in assets:
        cases.insert(3, Case("pdf_figures", assets["pdf_figures"], "done", min_chars=100,
                             build="the figures-carrying PDF as-is (arXiv 2206.01062)"))
    if "encrypted_pdf" in assets:
        cases.insert(5, Case("encrypted_pdf", assets["encrypted_pdf"], "refused",
                             expect_reason="corrupt_input",
                             build="the layered PDF encrypted with a user password"))
    return cases


def verdict_of(case: Case, record: dict) -> bool:
    if case.expect_state == "refused":
        return record["state"] == "rejected" and (
            not case.expect_reason or case.expect_reason in record["reason"]
        )
    return record["state"] == "done" and record["chars"] >= case.min_chars


def main() -> None:
    parser = argparse.ArgumentParser(description="probe picture/scan/PDF cases")
    parser.add_argument("--base", required=True, help="service base URL, e.g. http://127.0.0.1:18100")
    parser.add_argument("--assets", default="probe_assets", help="where case files and results live")
    parser.add_argument("--figures-pdf", default=None, help="a PDF carrying pictures, for the figure cases")
    parser.add_argument("--latvian-dir", default=None,
                        help="the latvian corpus directory (outside git); defaults to the tree's own")
    parser.add_argument("--scan-gt", default=None, help="ground-truth text for the scan case (CER)")
    parser.add_argument("--strict", action="store_true", help="exit 1 on any divergence")
    parser.add_argument("--only", default=None, help="run one case by name")
    args = parser.parse_args()

    assets_dir = Path(args.assets)
    figures = Path(args.figures_pdf) if args.figures_pdf else None
    latvian = Path(args.latvian_dir) if args.latvian_dir else DEFAULT_LATVIAN
    made = build_assets(assets_dir, figures, latvian)
    cases = cases_for(made)
    if args.only:
        cases = [case for case in cases if case.name == args.only]
        if not cases:
            raise SystemExit(f"no case named {args.only!r}")

    rows = []
    for case in cases:
        record = run_case(args.base, case, assets_dir)
        record["expect"] = (
            f"done>={case.min_chars} chars" if case.expect_state == "done"
            else f"refused:{case.expect_reason}"
        )
        record["verdict"] = "PASS" if verdict_of(case, record) else "FAIL"
        if case.name == "scan_latvian" and args.scan_gt and record["verdict"] == "PASS":
            record["cer"] = score_scan(record, Path(args.scan_gt), assets_dir)
        rows.append(record)
        print(f"{record['verdict']:4} {case.name:14} http={record['http']} "
              f"state={record['state']} reason={record['reason'][:60]!r} "
              f"chars={record['chars']} s={record['seconds']} reader={record['reader']} "
              f"expect={record['expect']} {record.get('cer', '')}")

    failures = [row["case"] for row in rows if row["verdict"] == "FAIL"]
    print(json.dumps(rows, ensure_ascii=False, indent=1))
    if failures:
        print(f"divergences: {failures}")
    if args.strict and failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
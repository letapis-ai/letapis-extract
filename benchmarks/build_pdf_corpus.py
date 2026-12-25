"""PDF cases of the reference set: text-layer, scanned and mixed PDFs.

Four kinds of case join `corpus_manifest.json`; the corpus stays outside git and is
rebuilt from the manifest:

- `pdf_docling`   — Docling's own PDFs (MIT) with Docling's markdown as ground truth,
                    downloaded at the manifest commit with sha256 per file;
- `pdf_latvian`   — the whole Latvian PDF (text layer; ground truth is its own
                    text layer, so the layer path is measured against what it reads),
                    a scan of its pages as one PDF, and a mix of layer and scan pages;
- `pdf_omni`      — a deterministic English subset of OmniDocBench: each page image is
                    downloaded at a pinned revision with sha256, wrapped into a one-page
                    image-only PDF, ground truth is the page text from the annotation.

OmniDocBench pages are for research only (README of the set): the script
downloads them for a measurement, and they are not passed on.

Usage:
    uv run python benchmarks/build_pdf_corpus.py --write-manifest   # plan + record sha256
    uv run python benchmarks/build_corpus.py --check                 # verify later
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "benchmarks" / "corpus_manifest.json"

OMNI_REPO = "https://huggingface.co/datasets/opendatalab/OmniDocBench"
OMNI_REVISION = "aa1ee96d106dbe53d0ae59474d75c6e6d9b53fec"
OMNI_ANNOTATION_SHA256 = "a45cd84b04ad8b793e775089640e6b681209abea33ead54c1828ddca35fae496"
# Pages per kind of source: manuals, books, papers, slides and press are the common ones.
OMNI_QUOTA = {
    "book": 10,
    "academic_literature": 8,
    "PPT2PDF": 8,
    "magazine": 6,
    "newspaper": 4,
    "exam_paper": 4,
}
OMNI_TEXT_CATEGORIES = ("title", "text_block")

DOCLING_COMMIT = "24b03bbd75eedc45e1213310b076401fe5dd40dd"
DOCLING_RAW = f"https://raw.githubusercontent.com/docling-project/docling/{DOCLING_COMMIT}"
DOCLING_PDFS = [
    "multi_page", "normal_4pages", "amt_handbook_sample", "2305.03393v1-pg9",
    "redp5110_sampled",
]

# Latvian PDF pages (1-based) for the scan and the mix.
LV_SCAN_PAGES = [1, 2, 3, 4, 5]
LV_MIX_PAGES = [("layer", 6), ("scan", 7), ("layer", 8), ("scan", 9)]


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def omni_usable_blocks(page: dict) -> list[dict]:
    """Text blocks of an OmniDocBench page that count as its text, in reading order."""
    blocks = [
        block for block in page.get("layout_dets", [])
        if block.get("category_type") in OMNI_TEXT_CATEGORIES
        and not block.get("ignore")
        and (block.get("text") or "").strip()
    ]
    return sorted(blocks, key=lambda block: block.get("order", 10**9))


def omni_ground_truth(page: dict) -> str:
    """The page text from the annotation: titles and paragraphs by reading order.

    Headers, footers, page numbers, figures, formulas and tables are left out: they are
    not what a plain-text measure of CER can judge fairly.
    """
    return "\n\n".join(block["text"].strip() for block in omni_usable_blocks(page))


def select_omni_pages(pages: list[dict], quota: dict[str, int] = OMNI_QUOTA) -> list[dict]:
    """A reproducible English subset: per source kind the first pages by a hash of the path.

    A page qualifies when it is English and carries at least three text blocks; the
    hash order spreads the pick over books instead of taking one book from the start.
    """
    chosen: list[dict] = []
    for source, count in quota.items():
        eligible = [
            page for page in pages
            if page["page_info"]["page_attribute"].get("language") == "english"
            and page["page_info"]["page_attribute"].get("data_source") == source
            and len(omni_usable_blocks(page)) >= 3
        ]
        eligible.sort(
            key=lambda page: hashlib.sha1(page["page_info"]["image_path"].encode()).hexdigest()
        )
        chosen.extend(eligible[:count])
    return chosen


def _download(url: str, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    url = urllib.parse.quote(url, safe=":/%")  # image names carry spaces and non-ASCII
    request = urllib.request.Request(url, headers={"User-Agent": "letapis-extract-benchmark"})
    with urllib.request.urlopen(request) as response, target.open("wb") as out:
        out.write(response.read())


def _fetch_checked(url: str, target: Path, sha256: str | None) -> str:
    if not target.is_file():
        _download(url, target)
    actual = sha256_of(target)
    if sha256 is not None and actual != sha256:
        raise SystemExit(f"sha256 mismatch for {url}: {actual} != {sha256}")
    return actual


def image_to_pdf(image: Path, target: Path) -> None:
    from PIL import Image

    target.parent.mkdir(parents=True, exist_ok=True)
    picture = Image.open(image).convert("RGB")
    # The page is an A4-wide sheet whatever the pixel size: the default 72 dpi would make a
    # 5000 px picture a 70-inch page.
    picture.save(target, "PDF", resolution=max(picture.width / 8.27, 1.0))


def build_omni(corpus_root: Path, cases: list[dict], annotation: dict | None = None) -> None:
    root = corpus_root / "omnidoc"
    annotation_path = root / "OmniDocBench.json"
    _fetch_checked(
        f"{OMNI_REPO}/resolve/{OMNI_REVISION}/OmniDocBench.json",
        annotation_path, OMNI_ANNOTATION_SHA256,
    )
    pages = {
        page["page_info"]["image_path"]: page
        for page in json.loads(annotation_path.read_text(encoding="utf-8"))
    }
    for case in cases:
        image = root / "images" / case["image"]
        _fetch_checked(case["origin_url"], image, case.get("origin_sha256"))
        image_to_pdf(image, corpus_root / case["source"])
        gt = corpus_root / case["groundtruth"]
        gt.parent.mkdir(parents=True, exist_ok=True)
        gt.write_text(omni_ground_truth(pages[case["image"]]) + "\n", encoding="utf-8")


def build_docling_pdfs(corpus_root: Path, cases: list[dict]) -> None:
    for case in cases:
        name = Path(case["source"]).stem
        _fetch_checked(
            f"{DOCLING_RAW}/tests/data/pdf/sources/{name}.pdf",
            corpus_root / case["source"], case.get("source_sha256"),
        )
        _fetch_checked(
            f"{DOCLING_RAW}/tests/data/pdf/groundtruth/{name}.md",
            corpus_root / case["groundtruth"], case.get("groundtruth_sha256"),
        )


def _pdftotext(pdf: Path, first: int, last: int) -> str:
    return subprocess.run(
        ["pdftotext", "-f", str(first), "-l", str(last), str(pdf), "-"],
        check=True, capture_output=True, text=True,
    ).stdout


def build_latvian_pdfs(corpus_root: Path) -> None:
    """Whole text PDF, scanned pages as one PDF, and a mix — from the Latvian source."""
    import pypdfium2 as pdfium
    from PIL import Image

    lv = corpus_root / "latvian"
    source = next(lv.glob("*.pdf"))
    out = corpus_root / "pdf" / "latvian"
    (out / "gt").mkdir(parents=True, exist_ok=True)
    (out / "lv_text.pdf").write_bytes(source.read_bytes())
    pages_total = len(pdfium.PdfDocument(str(source)))
    (out / "gt" / "lv_text.txt").write_text(_pdftotext(source, 1, pages_total), encoding="utf-8")

    def scan_pdf(numbers: list[int], target: Path) -> None:
        images = [
            Image.open(lv / "scans" / "pages" / f"page-{n:02d}.png").convert("RGB")
            for n in numbers
        ]
        images[0].save(
            target, "PDF", save_all=True, append_images=images[1:], resolution=200.0
        )

    scan_target = out / "lv_scan.pdf"
    scan_pdf(LV_SCAN_PAGES, scan_target)
    gt_scan = "".join(_pdftotext(source, n, n) for n in LV_SCAN_PAGES)
    (out / "gt" / "lv_scan.txt").write_text(gt_scan, encoding="utf-8")

    mixed = pdfium.PdfDocument.new()
    source_doc = pdfium.PdfDocument(str(source))
    for kind, number in LV_MIX_PAGES:
        if kind == "layer":
            mixed.import_pages(source_doc, pages=[number - 1])
        else:
            part = out / f"_scan_{number}.pdf"
            scan_pdf([number], part)
            mixed.import_pages(pdfium.PdfDocument(str(part)))
            part.unlink()
    mixed.save(str(out / "lv_mixed.pdf"))
    gt_mixed = "".join(_pdftotext(source, n, n) for _, n in LV_MIX_PAGES)
    (out / "gt" / "lv_mixed.txt").write_text(gt_mixed, encoding="utf-8")


def plan_cases(corpus_root: Path) -> list[dict]:
    """Download the origins, record sha256, and return the manifest entries."""
    cases: list[dict] = []
    for name in DOCLING_PDFS:
        case = {
            "id": f"pdf/docling/{name}", "format": "pdf", "kind": "pdf_docling",
            "source": f"pdf/docling/{name}.pdf", "groundtruth": f"pdf/docling/{name}.md",
            "libreoffice_dependent": False, "reader_path": "text_layer",
            "origin_url": f"{DOCLING_RAW}/tests/data/pdf/sources/{name}.pdf",
        }
        build_docling_pdfs(corpus_root, [case])
        case["source_sha256"] = sha256_of(corpus_root / case["source"])
        case["groundtruth_sha256"] = sha256_of(corpus_root / case["groundtruth"])
        cases.append(case)

    build_latvian_pdfs(corpus_root)
    for stem, path in (("lv_text", "text_layer"), ("lv_scan", "scan"), ("lv_mixed", "mixed")):
        case = {
            "id": f"pdf/latvian/{stem}", "format": "pdf", "kind": "pdf_latvian",
            "source": f"pdf/latvian/{stem}.pdf", "groundtruth": f"pdf/latvian/gt/{stem}.txt",
            "libreoffice_dependent": False, "reader_path": path,
            "groundtruth_sha256": sha256_of(corpus_root / "pdf" / "latvian" / "gt" / f"{stem}.txt"),
        }
        if stem == "lv_text":
            case["source_sha256"] = sha256_of(corpus_root / case["source"])
        cases.append(case)

    annotation_path = corpus_root / "omnidoc" / "OmniDocBench.json"
    _fetch_checked(
        f"{OMNI_REPO}/resolve/{OMNI_REVISION}/OmniDocBench.json",
        annotation_path, OMNI_ANNOTATION_SHA256,
    )
    pages = json.loads(annotation_path.read_text(encoding="utf-8"))
    for page in select_omni_pages(pages):
        image = page["page_info"]["image_path"]
        stem = Path(image).stem
        case = {
            "id": f"pdf/omni/{stem}", "format": "pdf", "kind": "pdf_omni",
            "source": f"omnidoc/pdf/{stem}.pdf", "groundtruth": f"omnidoc/gt/{stem}.txt",
            "libreoffice_dependent": False, "reader_path": "scan",
            "image": image, "data_source": page["page_info"]["page_attribute"]["data_source"],
            "origin_url": f"{OMNI_REPO}/resolve/{OMNI_REVISION}/images/{image}",
        }
        _fetch_checked(case["origin_url"], corpus_root / "omnidoc" / "images" / image, None)
        case["origin_sha256"] = sha256_of(corpus_root / "omnidoc" / "images" / image)
        build_omni(corpus_root, [case])
        case["groundtruth_sha256"] = sha256_of(corpus_root / case["groundtruth"])
        cases.append(case)
    return cases


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="build_pdf_corpus")
    parser.add_argument("--corpus-root", type=Path, default=ROOT / "data" / "benchmarks")
    parser.add_argument("--write-manifest", action="store_true",
                        help="plan the PDF cases and append them to corpus_manifest.json")
    args = parser.parse_args(argv)
    if not args.write_manifest:
        parser.error("nothing to do: use --write-manifest (build_corpus.py rebuilds from it)")
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    manifest["files"] = [f for f in manifest["files"] if f.get("format") != "pdf"]
    cases = plan_cases(args.corpus_root)
    manifest["files"].extend(cases)
    manifest["omnidocbench_origin"] = {
        "repo": OMNI_REPO, "revision": OMNI_REVISION,
        "annotation_sha256": OMNI_ANNOTATION_SHA256,
        "quota": OMNI_QUOTA,
        "selection": "English pages with at least three text blocks, per source kind the "
                     "first pages ordered by sha1 of the image path",
        "terms": "research only, not commercial (README of the set): the pages are "
                 "downloaded for a measurement and are not passed on",
    }
    MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"manifest: {len(cases)} PDF cases written")
    return 0


if __name__ == "__main__":
    sys.exit(main())

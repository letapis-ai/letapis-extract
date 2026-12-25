# Reference set of the reading service

One command compares every reader with the reference set and prints, per reader and file type,
how many files matched and what was missing. The set knows no reader by name: a file goes to
whoever the service itself would pick for its extension, so a new reader is measured without a
change here.

## What is in it

- `corpus_manifest.json`: where each file comes from (a path in a Docling `v2.156.0` clone, or a
  URL), its revision, sha256 and licence, and whether its reference text was made by LibreOffice.
- `build_corpus.py` builds the corpus into `data/benchmarks/`, outside git. Office files are
  copied from a local Docling clone. The Latvian PDF is downloaded, its pages are drawn with
  `pdftoppm -r 200`, and the reference of a page is its text layer, from `pdftotext`.
- `build_pdf_corpus.py` builds the PDF cases: Docling's own PDFs with their markdown as the
  reference, the Latvian PDF whole, its scans as one PDF, a mix of both kinds of page, and English
  pages of OmniDocBench, each wrapped into a PDF of one picture.
- `compare.py` is the measure: which lines and cells of the reference are found in the reader's
  output, after normalization. A file counts from a share of 0.95 by default.
- `run_benchmark.py` runs it all and prints the table and the differences.
- `measure_pdf_worker.py` measures the peak memory and time of one worker reading a PDF: pages
  with a text layer by the usual pipeline, scans by a model server (`MODEL_SERVER_URL`; `--scan`
  does not start without it). Stop the service first if they share the model server.

## Licences

The corpus itself is not in this repository.

- Docling's files and references: MIT, `LICENSE.docling` is put beside them.
- The Latvian document is not redistributed: the manifest names its source and checksum.
- **OmniDocBench is for research only, not for commercial use** (its own README). The script
  downloads the pages from their publisher. Do not pass them on.

## Commands

```bash
uv sync --extra dev
uv run python benchmarks/build_corpus.py --docling-clone /path/to/docling  # build the corpus
uv run python benchmarks/build_corpus.py --check                            # check its sha256
uv run python benchmarks/run_benchmark.py --json results.json               # compare every reader
uv run python benchmarks/run_benchmark.py --format pdf --json pdf.json      # the PDF cases alone
uv run python benchmarks/run_benchmark.py --format pdf --reader pdf \
    --model-url http://127.0.0.1:8321/v1/chat/completions                   # the same by the spare reader
MODEL_SERVER_URL=http://host:8321/v1/chat/completions \
  uv run python benchmarks/measure_pdf_worker.py --layer a.pdf --scan b.pdf # memory and time
uv run pytest tests/unit/test_benchmark_compare.py                          # tests of the measure
```

The LibreOffice mark only records where a reference came from. A file leaves the count when its
reference is empty or broken, or when the reader refused it; the report gives the reason.

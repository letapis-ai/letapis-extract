"""Probes: the pictures reader reads images and scans.

Images are DRAWN BY THE PROBE (PIL) — never copied from real files. The
model is not in the reader process: the probes aim the reader at a
model server over an OpenAI-compatible API (Granite-Docling, served e.g. by
mlx_vlm.server on a Mac or vLLM elsewhere).

Probes that need the real server are marked `model` and live in the integration
set only. Without MODEL_SERVER_URL they skip with a reason, not a mystery:
starting a server is a manual step, never a download inside a test.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from letapis_extract.readers.base import Refusal, ResultFolder

# The model server address for live probes: an OpenAI-compatible
# /v1/chat/completions URL, e.g. http://127.0.0.1:8321/v1/chat/completions.
MODEL_SERVER_URL = os.environ.get("MODEL_SERVER_URL", "")

requires_model_server = pytest.mark.skipif(
    not MODEL_SERVER_URL,
    reason="no model server address — set MODEL_SERVER_URL to run the live probes",
)


def _draw_text_image(path: Path, text: str = "LETAPIS PROBE 42") -> Path:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (900, 300), "white")
    ImageDraw.Draw(img).text((40, 120), text, fill="black")
    img.save(path)
    return path


def _draw_no_text_image(path: Path) -> Path:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (600, 600), "white")
    d = ImageDraw.Draw(img)
    d.ellipse((100, 100, 500, 500), outline="black", width=8)
    d.rectangle((250, 250, 350, 350), fill="black")
    img.save(path)
    return path


def test_picture_manifest_declares_image_extensions_and_heavy_class() -> None:
    # No model needed — the declaration alone.
    from letapis_extract.readers.pictures import manifest

    m = manifest()
    assert m.name
    # The image formats documents actually carry: jpg/gif/png.
    for ext in (".png", ".jpg", ".jpeg", ".gif"):
        assert ext in m.extensions, f"reader does not cover {ext}"
    assert m.resource_class == "heavy_vlm", m.resource_class
    assert m.protocol_version == 1
    # The declaration carries the way to build and what the model needs.
    assert m.build is not None
    assert m.requires, "requires must name the model modules"


@requires_model_server
@pytest.mark.model
def test_picture_reader_reads_synthetic_text_image(tmp_path: Path) -> None:
    from letapis_extract.readers.pictures import build_reader

    img = _draw_text_image(tmp_path / "probe.png")
    reader = build_reader(max_file_bytes=10_000_000, model_url=MODEL_SERVER_URL)
    result = reader.read(img, tmp_path / "work")
    assert isinstance(result, ResultFolder), f"expected a result, got {result!r}"
    md = result.markdown
    assert md.strip(), "empty result — «read» without text does not count"
    # The probe drew clean text; the model must return recognizable tokens.
    assert "LETAPIS" in md or "PROBE" in md or "42" in md, md


@requires_model_server
@pytest.mark.model
def test_picture_reader_image_without_text_gives_description_or_refusal(
    tmp_path: Path,
) -> None:
    from letapis_extract.readers.pictures import build_reader

    img = _draw_no_text_image(tmp_path / "blank.png")
    reader = build_reader(max_file_bytes=10_000_000, model_url=MODEL_SERVER_URL)
    result = reader.read(img, tmp_path / "work")
    if isinstance(result, Refusal):
        # A refusal is allowed only with a reason (no_text), never a bare empty.
        assert result.code == "no_text", result.code
        assert result.message, "refusal without a reason"
    else:
        assert isinstance(result, ResultFolder)
        assert result.markdown.strip(), "picture without text gave an empty result"


def test_picture_converter_is_cached_per_server_address(tmp_path: Path) -> None:
    # The model lives in a server, but the
    # converter aimed at it is still built once per address and shared by tasks —
    # the second task never pays the pipeline construction again. Building does
    # not contact the server, so this probe runs offline.
    from letapis_extract.readers import pictures

    url = "http://127.0.0.1:8321/v1/chat/completions"
    first = pictures._get_converter(url)
    second = pictures._get_converter(url)
    assert first is second, "the converter is rebuilt per call — tasks would pay construction twice"
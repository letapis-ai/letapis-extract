"""What the figure pass takes from the pictures reader: the words read, not the guess."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from letapis_extract.config import Settings
from letapis_extract.readers.base import Figure, ResultFolder
from letapis_extract.spool import SpoolLayout


def _png() -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), "white").save(buffer, "PNG")
    return buffer.getvalue()


class ModelAnswer:
    """The model's answer to a chart: a title read off it, its kind, and a phrase."""

    def convert(self, path, raises_on_error=True):
        from docling_core.types.doc import (
            DescriptionMetaField,
            DocItemLabel,
            DoclingDocument,
            PictureMeta,
        )
        from docling_core.types.doc.document import (
            PictureClassificationMetaField,
            PictureClassificationPrediction,
        )

        document = DoclingDocument(name="answer")
        document.add_text(label=DocItemLabel.TEXT, text="Kernel latency")
        document.add_picture().meta = PictureMeta(
            description=DescriptionMetaField(text="Latency falls as the context grows."),
            classification=PictureClassificationMetaField(
                predictions=[PictureClassificationPrediction(class_name="line_chart")]
            ),
        )
        return SimpleNamespace(document=document, errors=[], status=None)


def _pictures_reader():
    pytest.importorskip("docling")
    from letapis_extract.readers.pictures import build_reader

    return build_reader(max_file_bytes=10_000_000, converter_factory=ModelAnswer)


def test_an_unchecked_phrase_of_the_model_reaches_a_figure(tmp_path: Path) -> None:
    from letapis_extract.tasks.executor import Executor

    outcome = ResultFolder(markdown="doc", figures=[Figure(index=1, png=_png(), md="")])
    executor = Executor(Settings(), SpoolLayout(tmp_path / "spool"))
    outcomes, _ = executor._fill_figures(outcome, tmp_path, _pictures_reader(), "docs/a.docx")
    assert outcomes == {1: "text"}
    assert outcome.figures[0].md == "Kernel latency\n\nLine chart"


def test_a_picture_file_of_its_own_loses_the_description(tmp_path: Path) -> None:
    path = tmp_path / "chart.png"
    path.write_bytes(_png())
    result = _pictures_reader().read(path, tmp_path)
    assert "Latency falls as the context grows." in result.markdown

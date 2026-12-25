"""Probes of the character measure: synthetic pairs, never the corpus.

The line-containment measure fails on OCR output that reads the words
but breaks lines differently. This measure scores edit distance instead: CER
over characters, WER over words, after a normalization that folds case,
whitespace and hyphenated line breaks but keeps diacritics and punctuation —
a misread «ā» must stay a misread «ā», not vanish into «a». These probes pin
both sides of that rule on synthetic pairs.
"""

from __future__ import annotations

from benchmarks.cer_wer import (
    PAGE_CER_THRESHOLD,
    EditScore,
    counts,
    normalize,
    score_texts,
)


def test_identical_pair_scores_zero() -> None:
    gt = "Par importētajām precēm 61 210,00\nKOPSUMMA 80 311,64\n"
    score = score_texts(gt, gt)
    assert score.cer == 0.0, score
    assert score.wer == 0.0, score
    assert not score.skipped


def test_replaced_diacritic_is_an_error() -> None:
    # The red side: one letter differs by its accent — diacritics are kept.
    gt = "Par importētajām precēm.\n"
    out = "Par importētajam precēm.\n"
    score = score_texts(gt, out)
    assert score.cer is not None and score.cer > 0.0, score


def test_different_line_breaking_scores_zero() -> None:
    # Same words, different wrap and spacing: the containment measure would
    # lose every line here, the edit distance must not see a difference.
    gt = "Terorisma un proliferācijas\nfinansēšanas novēršanas\nvadlīnijas\n"
    out = "Terorisma un proliferācijas finansēšanas novēršanas vadlīnijas\n"
    score = score_texts(gt, out)
    assert score.cer == 0.0, score
    assert score.wer == 0.0, score


def test_hyphenated_line_break_is_joined() -> None:
    gt = "importēta-\njām precēm\n"
    out = "importētajām precēm\n"
    score = score_texts(gt, out)
    assert score.cer == 0.0, score


def test_empty_groundtruth_is_skipped() -> None:
    score = score_texts("   \n\n", "какой-то выход")
    assert score.skipped
    assert score.cer is None and score.wer is None


def test_empty_output_against_filled_groundtruth_scores_one() -> None:
    # The other edge: reference carries text, the reader returned nothing —
    # every reference character is deleted, so CER and WER are 1.0, not a skip.
    score = score_texts("Par importētajām precēm 61 210,00\n", "")
    assert score.cer == 1.0, score
    assert score.wer == 1.0, score
    assert not score.skipped


def test_markdown_dressing_does_not_score() -> None:
    # Link TEXT is content and stays; only the decoration around it goes.
    gt = "Atskaites gads 2025\n"
    out = "![logo](logo.png) [Atskaites gads](http://x/2025) <b></b> 2025\n"
    score = score_texts(gt, out)
    assert score.cer == 0.0, score


def test_counts_boundary_uses_threshold() -> None:
    assert counts(EditScore(PAGE_CER_THRESHOLD, 0.0))
    assert counts(EditScore(PAGE_CER_THRESHOLD + 0.001, 0.0)) is False
    assert counts(EditScore(None, None, skipped=True)) is False


def test_normalize_keeps_diacritics_and_punctuation() -> None:
    assert normalize("ĀČĒĢĪĶĻŅŠŪŽ, 61 210,00!") == "āčēģīķļņšūž, 61 210,00!"


def test_in_word_hyphen_survives_normalization() -> None:
    # «Al-Qaeda» must not fold into «AlQaeda» — hyphens inside words are content.
    score = score_texts("Al-Qaeda teroristu organizācija\n", "AlQaeda teroristu organizācija\n")
    assert score.cer is not None and score.cer > 0.0, score


def test_toc_leader_dots_and_table_pipes_are_dressing() -> None:
    # A flat TOC ground truth against a markdown table output: same words,
    # different serialization dressing — the edit distance must not see it.
    gt = "Saturs\nIevads .................................. 3\nSaīsinājumi ... 23\n"
    out = "## Saturs\n\n| Ievads     |  3 |\n|------------|----|\n| Saīsinājumi | 23 |\n"
    score = score_texts(gt, out)
    assert score.cer == 0.0, score
    assert score.wer == 0.0, score
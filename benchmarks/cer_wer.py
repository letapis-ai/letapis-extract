"""The second measure: normalized edit distance over characters and words.

The containment measure asks whether every ground-truth line appears
in the output whole. OCR output breaks lines differently, hyphenates and moves
reading order, so a line reads as «not found» even when the words were read
right. This measure scores the edit distance instead: CER over characters, WER
over words. The edit distance itself is jiwer's (Apache-2.0, pure Python over
rapidfuzz); the normalization here folds case, whitespace and hyphenated line
breaks but keeps diacritics and punctuation — a misread «ā» must stay a
misread «ā», not vanish into «a».
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

import jiwer

# A page counts when its CER stays within single-digit percent —
# ~0.04 is the SOTA level on OmniDocBench (clean documents).
PAGE_CER_THRESHOLD = 0.05

_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_HTML_TAG_RE = re.compile(r"<[^>\n]+>")
_RULE_LINE_RE = re.compile(r"^[\s|:\-]+$", re.M)
_TABLE_PIPE_RE = re.compile(r"\s*\|\s*")
_DOT_LEADER_RE = re.compile(r"\.{3,}")
_HEADING_RE = re.compile(r"^#{1,6}\s*", re.M)
_HYPHEN_BREAK_RE = re.compile(r"-\s*\n")
_SPACE_RE = re.compile(r"\s+")


@dataclass
class EditScore:
    """One file's edit scores; skipped when the ground truth carries no text."""

    cer: float | None
    wer: float | None
    skipped: bool = False


def normalize(text: str) -> str:
    """Fold the dressing that differs between serializers, keep the letters.

    Goes away: images, link URLs, tags, heading marks, table pipes and rule
    lines, dot leaders of a table of contents — serialization dressing that
    carries no letters (the containment measure never saw it either:
    it tokenizes on \\w+). Then NFC, hyphen-at-line-end joins, lowercase and
    whitespace collapsing. Diacritics, commas, digits and in-word hyphens are
    content here and stay: «Al-Qaeda» and «AlQaeda» must differ.
    """
    text = _IMAGE_RE.sub(" ", text)
    text = _LINK_RE.sub(r"\1", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = _HEADING_RE.sub("", text)
    text = _RULE_LINE_RE.sub(" ", text)
    text = _TABLE_PIPE_RE.sub(" ", text)
    text = _DOT_LEADER_RE.sub(" ", text)
    text = unicodedata.normalize("NFC", text)
    text = _HYPHEN_BREAK_RE.sub("", text)
    return _SPACE_RE.sub(" ", text.lower()).strip()


def score_texts(groundtruth: str, output: str) -> EditScore:
    """CER and WER of one file: ground-truth text against the reader's output."""
    ref = normalize(groundtruth)
    hyp = normalize(output)
    if not ref:
        return EditScore(cer=None, wer=None, skipped=True)
    if not hyp:
        # Every reference character is deleted; jiwer leaves the division to us.
        return EditScore(cer=1.0, wer=1.0)
    # Strings, not word lists: jiwer reads a list as one sentence per element
    # and demands equal sentence counts; normalized text is one flat sequence.
    return EditScore(cer=jiwer.cer(ref, hyp), wer=jiwer.wer(ref, hyp))


def counts(score: EditScore, threshold: float = PAGE_CER_THRESHOLD) -> bool:
    """Does the page pass the threshold? Skipped files stay out of the verdict."""
    if score.skipped or score.cer is None:
        return False
    return score.cer <= threshold + 1e-9
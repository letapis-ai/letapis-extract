"""Probes of the benchmark measure: synthetic pairs, never the corpus.

The measure answers one question per file: did the reader's output contain the
ground-truth content? Ground truth lines and table cells are matched as token
sequences inside the normalized output; a file counts when the matched share
reaches the threshold. These probes pin both sides of that rule and the
normalization that lets differently decorated but identical content pass.
"""

from __future__ import annotations

from benchmarks.compare import DEFAULT_THRESHOLD, CompareResult, compare_texts


def test_identical_content_with_different_decoration_counts() -> None:
    # The green side: same words, different markdown dressing.
    gt = """# Отчёт

Первая строка текста.

| Название | Значение |
|----------|----------|
| Ячейка А | 42         |
"""
    out = """Отчёт
=====

Первая строка текста.

Название | Значение
Ячейка А | 42
"""
    result = compare_texts(gt, out)
    assert result.counted, f"identical content failed: {result.missing}"
    assert result.ratio == 1.0
    assert result.missing == []


def test_changed_number_is_refused_and_named() -> None:
    # The red side: one digit differs, the line must be named as missing.
    gt = "Итого 42 рублей.\n"
    out = "Итого 43 рублей.\n"
    result = compare_texts(gt, out)
    assert not result.counted
    assert any("42" in item for item in result.missing), result.missing


def test_table_cell_is_compared_separately() -> None:
    gt = "| Код | Сумма |\n|---|---|\n| A1 | 100 |\n| B2 | 250 |\n"
    out = "| Код | Сумма |\n| A1 | 100 |\n| B2 | 999 |\n"
    result = compare_texts(gt, out)
    assert not result.counted
    assert any("250" in item for item in result.missing), result.missing
    assert not any("100" in item for item in result.missing), result.missing


def test_number_inside_a_longer_token_does_not_match() -> None:
    # «42» must not hide inside «1420»: containment is token-level.
    gt = "Значение 42.\n"
    out = "Значение 1420.\n"
    result = compare_texts(gt, out)
    assert not result.counted
    assert any("42" in item for item in result.missing), result.missing


def test_empty_groundtruth_is_skipped_not_counted() -> None:
    result = compare_texts("", "любой выход")
    assert result.skipped
    assert not result.counted
    assert result.total == 0


def test_latvian_diacritics_are_preserved_by_normalization() -> None:
    gt = "Par importētajām precēm 61 210,00\n"
    out = "Par importētajām precēm 61 210,00\n"
    assert compare_texts(gt, out).counted
    broken = "Par importētajam precēm 61 210,00\n"  # importētajām → importētajam
    result = compare_texts(gt, broken)
    assert not result.counted
    assert any("importētajām" in item for item in result.missing), result.missing


def test_threshold_sits_on_both_sides() -> None:
    # 20 items; missing 1 leaves ratio 0.95 (counts at >=), missing 2 gives 0.90.
    items = [f"Строка отчёта номер {i:02d}." for i in range(20)]
    gt = "\n".join(items) + "\n"

    def output(missing_indexes: set[int]) -> str:
        return "\n".join(
            line for i, line in enumerate(items) if i not in missing_indexes
        )

    one = compare_texts(gt, output({7}))
    assert one.ratio == 0.95
    assert one.counted, "ratio equal to the threshold must count"

    two = compare_texts(gt, output({7, 8}))
    assert two.ratio == 0.90
    assert not two.counted
    assert len(two.missing) == 2


def test_case_and_spacing_differences_do_not_break_matching() -> None:
    gt = "Gada pārskats 2025\n"
    out = "gada   pārskats   2025\n"
    assert compare_texts(gt, out).counted


def test_default_threshold_is_ninety_five_percent() -> None:
    assert DEFAULT_THRESHOLD == 0.95


def test_result_is_a_compare_result() -> None:
    result = compare_texts("текст\n", "текст\n")
    assert isinstance(result, CompareResult)

def test_duplicate_groundtruth_line_needs_duplicate_in_output() -> None:
    # One found fragment must not be counted twice.
    gt = "Повтор строк.\nПовтор строк.\n"
    out = "Повтор строк.\n"
    result = compare_texts(gt, out)
    assert result.total == 2
    assert result.matched == 1, f"the repeated line was counted twice: {result}"
    assert not result.counted


def test_repeated_long_line_is_consumed_once() -> None:
    # The same rule for a long item: the second copy has nothing left to match.
    gt = "Итоговая сумма за отчётный период.\nИтоговая сумма за отчётный период.\n"
    out = "Итоговая сумма за отчётный период.\n"
    result = compare_texts(gt, out)
    assert result.matched == 1 and result.total == 2
    assert not result.counted


def test_short_item_matches_only_whole_line_or_cell() -> None:
    # «Tax» inside «Unrelated tax notice» is not a match.
    result = compare_texts("Tax\n", "Unrelated tax notice here\n")
    assert not result.counted
    assert any(item == "Tax" for item in result.missing), result.missing
    # The green side: the same short item as a whole line of the output counts.
    assert compare_texts("Tax\n", "Tax\n").counted


def test_short_cell_does_not_match_inside_a_longer_cell() -> None:
    result = compare_texts("| Дата |\n", "| Дата создания отчёта |\n")
    assert not result.counted
    assert any("Дата" in item for item in result.missing), result.missing


def test_cer_summary_counts_cases_within_the_page_threshold_per_group() -> None:
    from benchmarks.run_benchmark import CaseOutcome, cer_summary

    def case(fmt: str, cer: float | None, skipped: bool = False) -> CaseOutcome:
        return CaseOutcome(case_id="x", fmt=fmt, reader="pdf", cer=cer, skipped=skipped)

    summary = cer_summary([
        case("pdf:scan", 0.01), case("pdf:scan", 0.05), case("pdf:scan", 0.40),
        case("pdf:scan", None, skipped=True), case("pdf:layer", 0.0),
    ])
    assert summary["pdf · pdf:scan"] == {"scored": 3, "within": 2, "median_cer": 0.05}
    assert summary["pdf · pdf:layer"] == {"scored": 1, "within": 1, "median_cer": 0.0}

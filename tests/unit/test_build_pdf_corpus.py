"""What the PDF reference set takes from an OmniDocBench page, and which pages."""

from __future__ import annotations

from benchmarks.build_pdf_corpus import omni_ground_truth, select_omni_pages


def _block(category: str, text: str, order: int, ignore: bool = False) -> dict:
    return {"category_type": category, "text": text, "order": order, "ignore": ignore}


def _page(path: str, source: str, language: str, blocks: list[dict]) -> dict:
    return {
        "layout_dets": blocks,
        "page_info": {
            "image_path": path,
            "page_attribute": {"data_source": source, "language": language},
        },
    }


def test_ground_truth_is_titles_and_paragraphs_in_reading_order() -> None:
    page = _page("a.png", "book", "english", [
        _block("text_block", "Second paragraph.", 2),
        _block("title", "Chapter One", 1),
        _block("text_block", "Third paragraph.", 3),
    ])
    assert omni_ground_truth(page) == "Chapter One\n\nSecond paragraph.\n\nThird paragraph."


def test_ground_truth_leaves_out_what_a_text_measure_cannot_judge() -> None:
    page = _page("a.png", "book", "english", [
        _block("header", "Running head", 0),
        _block("title", "Chapter One", 1),
        _block("figure", "", 2),
        _block("equation_isolated", "E=mc^2", 3),
        _block("text_block", "Masked text.", 4, ignore=True),
        _block("text_block", "Body.", 5),
        _block("page_number", "17", 6),
    ])
    assert omni_ground_truth(page) == "Chapter One\n\nBody."


def _book(name: str, language: str = "english", blocks: int = 3) -> dict:
    return _page(name, "book", language,
                 [_block("text_block", f"text {i}", i) for i in range(blocks)])


def test_selection_takes_english_pages_with_enough_text_up_to_the_quota() -> None:
    pages = [
        _book("e1.png"), _book("e2.png"), _book("e3.png"),
        _book("zh.png", language="simplified_chinese"),
        _book("thin.png", blocks=2),
    ]
    picked = select_omni_pages(pages, quota={"book": 2})
    names = [p["page_info"]["image_path"] for p in picked]
    assert len(names) == 2
    assert set(names) <= {"e1.png", "e2.png", "e3.png"}


def test_selection_is_reproducible_and_independent_of_input_order() -> None:
    pages = [_book(f"p{i}.png") for i in range(10)]
    forward = select_omni_pages(pages, quota={"book": 4})
    backward = select_omni_pages(list(reversed(pages)), quota={"book": 4})
    assert [p["page_info"]["image_path"] for p in forward] == [
        p["page_info"]["image_path"] for p in backward
    ]

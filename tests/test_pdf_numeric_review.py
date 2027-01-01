from contextlib import contextmanager
from io import BytesIO
from unittest.mock import Mock

import pytest

from parsecore.pdf_numeric_review import review_numeric_lines

pdf = pytest.importorskip("pymupdf")
pdfplumber = pytest.importorskip("pdfplumber")
pytest.importorskip("numpy")


@contextmanager
def _sample(*, hidden=False, extra="", cover=False):
    with pdf.open() as doc:
        page = doc.new_page(width=250, height=140)
        page.insert_text((20, 40), "B123456789" + extra, render_mode=3 if hidden else 0)
        if cover:
            page.draw_rect((19, 25, 110, 46), fill=(1, 1, 1))
        with pdfplumber.open(BytesIO(doc.tobytes())) as reader:
            yield reader.pages[0], doc


def _line(**kwargs):
    return dict({
        "text": "8123456789", "source_kind": "pdf_ocr_fallback", "confidence": .78,
        "bbox": (18, 27, 84, 45),
    }, **kwargs)


def _conflict(**kwargs):
    return _line(review_reason="ocr_numeric_conflict", review_candidate="B123456789", **kwargs)


def test_exact_opaque_painted_native_line_marks_evidence_without_editing_text():
    with _sample() as (page, doc):
        line = _conflict()
        review_numeric_lines(page, [line], None, .5, document=doc)
        assert line == _conflict(numeric_native_verified=True)


@pytest.mark.parametrize("options", [{"hidden": True}, {"extra": "1"}, {"cover": True}])
def test_conflict_survives_invisible_incomplete_or_occluded_native_text(options):
    with _sample(**options) as (page, doc):
        line = _conflict()
        review_numeric_lines(page, [line], None, .5, document=doc)
        assert line == _conflict()


def test_missing_or_misaligned_evidence_never_clears_a_review():
    with _sample() as (page, doc):
        line = _conflict()
        review_numeric_lines(page, [line], None, .5)
        assert line == _conflict()
        page.chars[0]["matrix"] = (1, 0, 0, 1, 0, 0)
        review_numeric_lines(page, [line], None, .5, document=doc)
        assert line == _conflict()


def test_isolated_substitution_adds_a_review_only_and_is_bounded():
    with _sample() as (page, doc):
        lines = [_line() for _ in range(5)]
        recognize = Mock(return_value=([("8123456789", .97), ("B123456789", .91)], 0))
        review_numeric_lines(page, lines, recognize, .5, document=doc)
        assert recognize.call_count == 4
        assert lines == [_conflict()] * 4 + [_line()]


@pytest.mark.parametrize("readings", [
    [("8123456789", .98), ("08123456789", .96)],
    [("B123456789", .94), ("9123456789", .96)],
    [("B123456789", .82), ("8123456789", .99)],
    [("B123456789", .94), ("8123456789", float("nan"))],
    [("B123456789", .99)],
])
def test_neighbours_ties_and_weak_or_broken_reads_do_not_add_candidates(readings):
    with _sample() as (page, doc):
        line = _line()
        review_numeric_lines(page, [line], lambda _: (readings, 0), .9, document=doc)
        assert line == _line()


def test_preserve_other_reviews_and_skip_table_pages():
    with _sample() as (page, doc):
        recognize = Mock()
        line = _line(review_reason="ocr_text_conflict")
        review_numeric_lines(page, [line, _line(bbox=None), _line(confidence=.98)], recognize, .5,
                             document=doc)
        review_numeric_lines(page, [_line(row_index=0), _line()], recognize, .5, document=doc)
        assert line == _line(review_reason="ocr_text_conflict")
        recognize.assert_not_called()


def test_verified_reconciliation_requires_an_exact_paragraph_mapping():
    from parsecore.parsers import _apply_verified_numbers

    with _sample() as (page, doc):
        line = _conflict()
        review_numeric_lines(page, [line], None, .5, document=doc)
        text = line["text"]
        assert _apply_verified_numbers(text + " extra", [line]) == text + " extra"
        assert line == _conflict(numeric_native_verified=True)
        # The identical first reading belongs to another row, not this glyph box.
        first = _line(bbox=(18, 1, 84, 19))
        result = _apply_verified_numbers(text + "\n" + text, [first, line])
        assert result == text + "\nB123456789"
        assert first["text"] == text
        assert line["text"] == "B123456789" and line["source_kind"] == "pdf_native_text"
        assert line["ocr_original"] == text and line["ocr_original_confidence"] == .78
        assert "review_reason" not in line and "review_candidate" not in line

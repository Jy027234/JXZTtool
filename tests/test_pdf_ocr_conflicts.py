from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from parsecore.models import ParseRequest
from parsecore.ocr import RapidOcrEngineAdapter
from parsecore.parsers import PdfTextParser
from parsecore.pdf_ocr_conflicts import mark_body_conflicts

Image = pytest.importorskip("PIL.Image")
pytest.importorskip("numpy")


def _line(**overrides):
    return dict({
        "source_kind": "pdf_ocr_fallback", "text": "1234567890",
        "confidence": 0.84, "bbox": (10, 10, 110, 25),
    }, **overrides)


def _page():
    return SimpleNamespace(
        width=200, height=200,
        to_image=Mock(return_value=SimpleNamespace(original=Image.new("RGB", (800, 800)))),
    )


def test_competing_reading_reaches_pdf_parser_without_changing_content():
    pytest.importorskip("pdfplumber")
    pytest.importorskip("pypdf")

    class MemoryPdf(BytesIO):
        def __fspath__(self):
            return "synthetic.pdf"

    class SyntheticAdapter(RapidOcrEngineAdapter):
        def __call__(self, source, **kwargs):
            return [[[(10, 10), (110, 10), (110, 25), (10, 25)], "1234567890", 0.84]], {}

    data = BytesIO()
    Image.new("RGB", (200, 200), "white").save(data, format="PDF", resolution=72)

    parser = PdfTextParser(
        media_types=["application/pdf"], extensions=[".pdf"],
        options={"post_process": {
            "dual_channel": True, "ocr_bad_pages": True, "ocr_render_resolution": 72,
            "parse_cache": False, "ocr_cache": False,
        }},
    )
    recognize = Mock(return_value=([("1234567899", 0.90)] * 2, 0))
    engine = SyntheticAdapter(SimpleNamespace(text_recognizer=recognize))
    parser._ensure_pdf_ocr_engine = Mock(return_value=(engine, None, 0.0))
    blocks = parser.parse(ParseRequest(
        doc_id="scan", file_path=MemoryPdf(data.getvalue()), media_type="application/pdf",
    ))
    line, = [l for b in blocks for l in b.metadata.get("lines", [])]
    assert line["text"] == "1234567890" and line["confidence"] == 0.84
    assert line["review_candidate"] == "1234567899"
    assert line["review_reason"] == "ocr_numeric_conflict"
    assert any(b.content == line["text"] for b in blocks)
    recognize.assert_called_once()


@pytest.mark.parametrize("results", [
    [("12345 67890", 0.98)] * 2,
    [("12345", 0.99), ("12346", 0.99)],
    [("12345", 0.75)] * 2,
    [("12345", float("nan"))] * 2,
    [("12345", 0.96)],
])
def test_no_candidate_from_same_weak_or_incomplete_readings(results):
    line = _line()
    mark_body_conflicts(_page(), [line], lambda _: (results, 0), 0.5)
    assert line == _line()


def test_skip_grid_native_strong_and_oversized_pages():
    page = _page()
    recognize = Mock()
    mark_body_conflicts(page, [_line(_scan_grid=([], [])), _line()], recognize, 0.5)
    mark_body_conflicts(page, [_line(source_kind="pdf_native"), _line(confidence=0.98)], recognize, 0.5)
    page.width = 20000
    mark_body_conflicts(page, [_line()], recognize, 0.5)
    page.to_image.assert_not_called()
    recognize.assert_not_called()


def test_bounded_short_line_checks_keep_prior_reviews_on_failure():
    page = _page()
    lines = [_line(text="ABC", confidence=0.61) for _ in range(8)]
    lines[0]["review_reason"] = "prior_review"
    recognize = Mock(side_effect=[RuntimeError(), *[([("ABD", 0.91)] * 2, 0)] * 3])
    mark_body_conflicts(page, lines, recognize, 0.5)
    page.to_image.assert_called_once()
    assert recognize.call_count == 4
    assert lines[0]["review_reason"] == "prior_review"
    assert "review_reason" not in lines[1]
    assert sum(l.get("review_reason") == "ocr_text_conflict" for l in lines) == 3


def test_alternate_requires_support_in_both_tight_and_wide_views():
    line = _line()
    recognize = Mock(side_effect=[
        ([("１２３４５", 0.90), (line["text"], 0.95)], 0),
        ([("12345", 0.91), ("neighbor", 0.99)], 0),
    ])
    mark_body_conflicts(_page(), [line], recognize, 0.5)
    assert line == _line(review_reason="ocr_numeric_conflict", review_candidate="１２３４５")
    widths = [im.shape[1] for call in recognize.call_args_list for im in call.args[0]]
    assert len(set(widths)) == 4


@pytest.mark.parametrize("confirmation", [
    [("other", 0.99)] * 2,
    [("altered", 0.93)] * 2,
    [("altered", 0.99), ("competing", 0.99)],
    [("altered", 0.99)],
    RuntimeError("recognizer unavailable"),
])
def test_wide_views_cannot_override_threshold_ties_or_failure(confirmation):
    line = _line()
    recognize = Mock(side_effect=[
        ([("altered", 0.99), ("competing", 0.98)], 0),
        confirmation if isinstance(confirmation, Exception) else (confirmation, 0),
    ])
    mark_body_conflicts(_page(), [line], recognize, 0.95)
    assert line == _line()
    assert recognize.call_count == 2


def _white_page():
    page = _page()
    page.to_image.return_value.original = Image.new("RGB", (800, 800), "white")
    return page


@pytest.mark.parametrize("empty_score", [0.0, 1e-6])
def test_sparse_fragment_has_distinct_review_only_after_four_empty_reads(empty_score):
    line = _line(text="ABC", confidence=0.78)
    recognize = Mock(return_value=([("", empty_score)] * 2, 0))
    mark_body_conflicts(_white_page(), [line], recognize, 0.5)
    assert line == _line(text="ABC", confidence=0.78, review_reason="ocr_unconfirmed_fragment")
    assert recognize.call_count == 2


@pytest.mark.parametrize("confirmation", [
    [("", 0.0), ("?", 0.1)],
    [("", 0.0), ("ABC", 0.95)],
    [("", 0.0), ("", float("nan"))],
    [("", 0.0)],
    [("", 0.9)] * 2,
])
def test_fragment_needs_four_valid_empty_reads(confirmation):
    line = _line(text="A", confidence=0.65)
    recognize = Mock(side_effect=[([("", 0.0)] * 2, 0), (confirmation, 0)])
    mark_body_conflicts(_white_page(), [line], recognize, 0.5)
    assert line == _line(text="A", confidence=0.65)


def test_skip_inked_fragments_and_retain_priority_and_per_page_limit():
    line = _line(text="ABC", confidence=0.75)
    recognize = Mock(return_value=([("", 0.0)] * 2, 0))
    mark_body_conflicts(_page(), [line], recognize, 0.5)
    assert line == _line(text="ABC", confidence=0.75)
    recognize.assert_called_once()
    recognize.reset_mock()
    page = _white_page()
    lines = [line.copy() for _ in range(6)] + [_line(), _line(text="A", confidence=0.92)]
    mark_body_conflicts(page, lines, recognize, 0.5)
    page.to_image.assert_called_once()
    assert recognize.call_count == 7
    assert [i for i, item in enumerate(lines) if item.get("review_reason")] == [0, 1, 2]

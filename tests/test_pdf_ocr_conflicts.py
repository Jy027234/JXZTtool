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

from unittest.mock import Mock

import pytest

from parsecore.garble import detect_page_garble_reason
from parsecore.models import ParseRequest
from parsecore.parsers import PdfTextParser
from parsecore.pdf_native_review import corroborated_native_page

pdf = pytest.importorskip("pymupdf")
plumber = pytest.importorskip("pdfplumber")


def sample(tmp_path, hidden=False, grid=False, picture=False):
    path = tmp_path / "synthetic.pdf"
    with pdf.open() as doc:
        page = doc.new_page(width=420, height=560)
        for i in range(6):
            page.insert_text((25, 45 + 30 * i), "这是一段用于核对文字顺序和原生字符位置的中文段落",
                             fontname="china-s", fontsize=11, render_mode=3 if hidden else 0)
        page.insert_text((25, 260), "R 1024", fontsize=11)
        if grid:
            for i in range(5):
                page.draw_line((25, 300 + i*40), (345, 300 + i*40))
                page.draw_line((25 + i*80, 300), (25 + i*80, 460))
            for r in range(4):
                for c in range(4):
                    page.insert_text((32 + c*80, 320 + r*40), f"X{r}{c}")
        if picture:
            pix = pdf.Pixmap(pdf.csRGB, (0, 0, 300, 200), 0)
            pix.clear_with(160)
            page.insert_image((25, 300, 325, 500), stream=pix.tobytes("png"))
        doc.save(path)
    return path


def test_language_distribution_alone_cannot_overwrite_confirmed_native_text(tmp_path):
    path = sample(tmp_path)
    with plumber.open(path) as p, pdf.open(path) as d:
        page = p.pages[0]
        text = page.extract_text()
        assert detect_page_garble_reason(text, min_cid_tokens=5, min_cid_char_ratio=.25) == "script_distribution_anomaly"
        assert corroborated_native_page(d, page, text)
        assert not corroborated_native_page(d, page, text.replace("1024", "1025"))
        assert not corroborated_native_page(None, page, text)
        ch = page.chars[0]
        ch["matrix"] = (*ch["matrix"][:4], 1, 2)
        assert not corroborated_native_page(d, page, text)
    parser = PdfTextParser(media_types=["application/pdf"], extensions=[".pdf"],
                           options={"post_process": {"dual_channel": True, "ocr_bad_pages": True,
                                                     "parse_cache": False, "ocr_cache": False}})
    parser._ensure_pdf_ocr_engine = Mock(return_value=(None, "unavailable", 0))
    request = ParseRequest(doc_id="mixed", file_path=str(path), media_type="application/pdf")
    blocks = parser.parse(request)
    assert any(b.metadata.get("native_script_verified") and "1024" in b.content for b in blocks)
    parser._ensure_pdf_ocr_engine.assert_not_called()
    forced = parser.parse(ParseRequest(doc_id="forced", file_path=str(path),
                                       media_type="application/pdf", options={"enable_ocr": True}))
    assert not any(b.metadata.get("native_script_verified") for b in forced)
    parser._ensure_pdf_ocr_engine.assert_called_once()


def test_invisible_native_text_cannot_suppress_ocr(tmp_path):
    path = sample(tmp_path, hidden=True)
    with plumber.open(path) as p, pdf.open(path) as d:
        page = p.pages[0]
        assert not corroborated_native_page(d, page, page.extract_text())


def test_table_body_is_verified_separately_without_losing_grid(tmp_path):
    path = sample(tmp_path, grid=True)
    parser = PdfTextParser(media_types=["application/pdf"], extensions=[".pdf"],
                           options={"post_process": {"dual_channel": True, "ocr_bad_pages": True,
                                                     "parse_cache": False, "ocr_cache": False}})
    parser._ensure_pdf_ocr_engine = Mock(return_value=(None, "unavailable", 0))
    blocks = parser.parse(ParseRequest(doc_id="grid", file_path=str(path), media_type="application/pdf"))
    tables = [b for b in blocks if b.type == "table"]
    assert len(tables) == 1 and tables[0].metadata["cells"][3][2] == "X32"
    body = [b for b in blocks if b.type == "paragraph"]
    assert any(b.metadata.get("native_script_verified") and "1024" in b.content for b in body)
    assert all("X32" not in b.content for b in body)


def test_verified_native_body_preserves_illustration_ocr_and_review(tmp_path):
    from parsecore.parsers import _OcrStageTimings, _separate_illustration_lines

    path = sample(tmp_path, picture=True)
    body = {"text": "R 9024", "bbox": (24, 251, 60, 259), "source_kind": "pdf_ocr_fallback"}
    picture = {"text": "FIGURE", "bbox": (50, 320, 90, 340), "source_kind": "pdf_ocr_fallback",
               "review_reason": "ocr_text_conflict"}
    with plumber.open(path) as p, pdf.open(path) as d:
        page = p.pages[0]
        text = page.extract_text()
        assert not corroborated_native_page(d, page, text)
        assert corroborated_native_page(d, page, text, separate_images=True)
        for bad in (dict(body, review_reason="ocr_numeric_conflict"), dict(body, bbox=None),
                    dict(body, bbox=(24, 250, 60, 340)), dict(body, bbox=(24, 275, 60, 280))):
            assert not _separate_illustration_lines(page, text, [bad, picture])
    parser = PdfTextParser(media_types=["application/pdf"], extensions=[".pdf"],
                           options={"post_process": {"dual_channel": True, "ocr_bad_pages": True,
                                                     "parse_cache": False, "ocr_cache": False}})
    parser._maybe_recover_page_with_ocr = Mock(return_value=(
        "R 9024\nFIGURE", "script_distribution_anomaly", None, _OcrStageTimings(ocr_lines=[body, picture])))
    blocks = parser.parse(ParseRequest(doc_id="picture", file_path=str(path), media_type="application/pdf"))
    lines = [line for b in blocks for line in b.metadata.get("lines", ())]
    assert any("1024" in l["text"] and l["source_kind"] == "pdf_native_text" for l in lines)
    assert any(l["text"] == "FIGURE" and l["source_kind"] == "pdf_ocr_image_region"
               and l["review_reason"] == "ocr_text_conflict" for l in lines)
    assert not any("9024" in b.content for b in blocks)

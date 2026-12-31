from unittest.mock import Mock

import pytest

from parsecore.garble import detect_page_garble_reason
from parsecore.models import ParseRequest
from parsecore.parsers import PdfTextParser
from parsecore.pdf_native_review import corroborated_native_page

pdf = pytest.importorskip("pymupdf")
plumber = pytest.importorskip("pdfplumber")


def sample(tmp_path, hidden=False):
    path = tmp_path / "synthetic.pdf"
    with pdf.open() as doc:
        page = doc.new_page(width=420, height=560)
        for i in range(6):
            page.insert_text((25, 45 + 30 * i), "这是一段用于核对文字顺序和原生字符位置的中文段落",
                             fontname="china-s", fontsize=11, render_mode=3 if hidden else 0)
        page.insert_text((25, 260), "R 1024", fontsize=11)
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

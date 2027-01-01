import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from parsecore.models import ParseRequest
from parsecore.ocr import RapidOcrEngineAdapter
from parsecore.parsers import PdfTextParser
from parsecore.pdf_ocr_conflicts import group_fragment_evidence, mark_body_conflicts
from parsecore.recognition_review import recognition_items

Image = pytest.importorskip("PIL.Image")
pytest.importorskip("numpy")


def _layout(number, *, text="ABC", edit=None, geometry=0, blank=False):
    raster = Image.new("RGB", (800, 800), "white")
    if not blank:
        raster.paste((215, 215, 215), (65, 60, 82, 85))
    if edit:
        raster.putpixel(*edit)
    page = SimpleNamespace(
        width=200, height=200, images=[dict(x0=geometry, top=0, x1=200, bottom=200)],
        to_image=Mock(return_value=SimpleNamespace(original=raster)),
    )
    line = dict(text=text, confidence=0.73, source_kind="pdf_ocr_fallback",
                line_id=f"p{number}:l1", page_number=number, bbox=(10, 10, 40, 25))
    mark_body_conflicts(page, [line], lambda _: ([("", 0.0)] * 2, 0), 0.5)
    assert line["review_reason"] == "ocr_unconfirmed_fragment"
    # Simulate the page-cache round trip, including fresh/cache mixed runs.
    return SimpleNamespace(page_number=number, ocr_lines=[json.loads(json.dumps(line))])


def test_same_image_group_is_local_and_requires_distinct_pages():
    layouts = [_layout(1), _layout(2), _layout(2), _layout(3, text="XYZ")]
    group_fragment_evidence(layouts)
    lines = [page.ocr_lines[0] for page in layouts]
    assert [line["text"] for line in lines] == ["ABC", "ABC", "ABC", "XYZ"]
    assert all(line["fragment_group"] == 1 and line["fragment_pages"] == 3 for line in lines)
    assert all(line["fragment_evidence"] == "repeated_image_patch" for line in lines)
    assert all("_fragment_patch" not in line for line in lines)
    assert all(line["review_reason"] == "ocr_unconfirmed_fragment" for line in lines)
    other = [_layout(1), _layout(1), _layout(2)]
    group_fragment_evidence(other)
    assert all(page.ocr_lines[0]["fragment_evidence"] == "unresolved" for page in other)


def test_one_changed_margin_pixel_layout_or_ink_prevents_grouping():
    layouts = [
        _layout(1), _layout(2), _layout(3, edit=((33, 33), (255, 254, 255))),
        _layout(4, geometry=1), _layout(5, edit=((71, 67), (0, 0, 0))),
        *[_layout(i, blank=True) for i in (6, 7, 8)],
    ]
    group_fragment_evidence(layouts)
    for page in layouts:
        line, = page.ocr_lines
        expected = "ink_present" if page.page_number == 5 else "unresolved"
        assert line["fragment_evidence"] == expected
        assert "fragment_group" not in line
        assert line["review_reason"] == "ocr_unconfirmed_fragment"


def test_pdf_parse_repeated_patch_retains_a_review_per_page():
    pytest.importorskip("pdfplumber")
    pytest.importorskip("pypdf")

    class MemoryPdf(BytesIO):
        def __fspath__(self):
            return "synthetic-fragments.pdf"

    class Adapter(RapidOcrEngineAdapter):
        def __call__(self, source, **kwargs):
            return [[[(10, 10), (40, 10), (40, 25), (10, 25)], "ABC", 0.73]], {}

    image = Image.new("RGB", (200, 200), "white")
    image.paste((215, 215, 215), (16, 15, 21, 22))
    data = BytesIO()
    image.save(data, format="PDF", resolution=72, save_all=True, append_images=[image, image])
    parser = PdfTextParser(
        media_types=["application/pdf"], extensions=[".pdf"],
        options={"post_process": {
            "dual_channel": True, "ocr_bad_pages": True, "ocr_render_resolution": 72,
            "parse_cache": False, "ocr_cache": False,
        }},
    )
    engine = Adapter(SimpleNamespace(text_recognizer=lambda _: ([("", 0.0)] * 2, 0)))
    parser._ensure_pdf_ocr_engine = Mock(return_value=(engine, None, 0.0))
    blocks = parser.parse(ParseRequest(
        doc_id="example", file_path=MemoryPdf(data.getvalue()), media_type="application/pdf",
    ))
    items = [i for i in recognition_items(blocks) if i["code"] == "ocr_unconfirmed_fragment"]
    assert sorted(i["page"] for i in items) == [1, 2, 3]
    assert all(i["fragment_group"] == 1 and i["fragment_pages"] == 3 for i in items)
    assert all(i["fragment_evidence"] == "repeated_image_patch" for i in items)
    assert "_fragment_patch" not in repr(blocks)

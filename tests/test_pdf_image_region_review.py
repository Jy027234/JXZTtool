"""Image overlap diagnostics never remove a suspected character or change OCR text."""

from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image, ImageDraw

from parsecore.pdf_region_review import review_displaced_regions


def _review(*, line=None, alternate="Alpha", marks=(), picture_right=100, tables=()):
    raster = Image.new("RGB", (100, 60), "white")
    ImageDraw.Draw(raster).rectangle((20, 22, 46, 30), fill="black")
    sharp = raster.resize((300, 180), Image.Resampling.NEAREST)
    for scale, x, y in marks:
        (raster if scale == 1 else sharp).putpixel((x, y), (255, 254, 255))
    page = SimpleNamespace(
        width=100, height=60,
        images=[dict(x0=0, top=0, x1=picture_right, bottom=60)],
        to_image=Mock(return_value=SimpleNamespace(original=sharp)),
    )
    original = dict(bbox=[10, 18, 95, 36], reason="unrecovered_text")
    failures = [dict(original)]
    row = dict(bbox=[15, 20, 50, 34], text="Alpha", confidence=.96, source_kind="pdf_ocr_fallback")
    row.update(line or {})
    previous = dict(row)
    recognize = Mock(return_value=([(alternate, .98)], .01))
    results = review_displaced_regions(page, raster, failures, [row], tables, recognize, .5)
    assert results == ([], []) and row == previous and len(failures) == 1
    assert original.items() <= failures[0].items()
    assert failures[0]["region_reason"] == ("masked_table" if tables else "image_overlap")
    return failures[0]


def test_unconfirmed_and_disagreeing_rows_keep_all_their_ink():
    for data, detail in [
        (dict(line={"confidence": .5}), "image_line_unconfirmed"),
        (dict(alternate=""), "image_line_unconfirmed"),
        (dict(alternate="Beta"), "image_line_conflict"),
        (dict(line={"review_reason": "ocr_numeric_conflict"}), "image_line_conflict"),
        (dict(line={"bbox": [10, 48, 70, 54]}), "image_without_line"),
    ]:
        item = _review(**data)
        assert item["image_detail"] == detail
        assert item["review_bbox"] == [20, 22, 47, 31]


def test_one_faint_pixel_in_either_render_remains_locatable():
    for marks, box in [
        ([(1, 53, 20)], [53, 20, 54, 21]),
        ([(3, 201, 90)], [67, 30, 202 / 3, 91 / 3]),
        ([(1, 53, 20), (3, 201, 90)], [53, 20, 202 / 3, 91 / 3]),
    ]:
        item = _review(marks=marks)
        assert item["image_detail"] == "image_uncovered_ink"
        assert item["review_bbox"] == box
        outside = _review(marks=marks, picture_right=51)
        assert outside["image_detail"] == "outside_image_ink"
        assert outside["review_bbox"] == box


def test_masked_area_cannot_be_localized_from_an_incomplete_render():
    item = _review(tables=[[40, 10, 60, 25]])
    assert "review_bbox" not in item and "image_detail" not in item


def test_page_ocr_keeps_mixed_image_diagnostics_and_original_location():
    from unittest.mock import patch

    from parsecore.ocr import RapidOcrEngineAdapter
    from parsecore.parsers import PdfTextParser, _PageLayout, _attach_page_layout_metadata

    raster = Image.new("RGB", (150, 100), "white")
    ImageDraw.Draw(raster).rectangle((20, 24, 60, 32), fill="black")
    sharp = raster.resize((450, 300), Image.Resampling.NEAREST)
    cid = "(cid:7)" * 8
    page = SimpleNamespace(
        width=150, height=100, images=[dict(x0=10, top=20, x1=110, bottom=36)],
        chars=[{"text": "(cid:7)"}] * 16,
        extract_text_lines=lambda: [
            dict(text=cid, x0=10, x1=110, top=y, bottom=y + 16) for y in (20, 130)
        ],
        to_image=Mock(side_effect=[SimpleNamespace(original=raster), SimpleNamespace(original=sharp)]),
    )
    engine = RapidOcrEngineAdapter(SimpleNamespace(text_recognizer=Mock()))
    parser = PdfTextParser(media_types=["application/pdf"], extensions=[".pdf"])
    existing = [[[[12, 70], [86, 70], [86, 80], [12, 80]], "Summary", .99]]
    with patch.object(parser, "_ensure_pdf_ocr_engine", return_value=(engine, None, 0)), patch.object(
        RapidOcrEngineAdapter, "__call__", return_value=(existing, {}),
    ):
        text, _, error, timings = parser._maybe_recover_page_with_ocr(page, [], 1, cid + "\n" + cid)
    assert not error and text == "Summary" and not timings.ocr_region_evidence
    metadata = {}
    _attach_page_layout_metadata(metadata, _PageLayout(
        page_number=1, width=150, height=100, ocr_region_failures=timings.ocr_region_failures,
    ))
    assert metadata["ocr_region_failures"] == [{
        "bbox": [10, 20, 110, 36], "reason": "unrecovered_text", "region_reason": "image_overlap",
        "image_detail": "image_without_line", "review_bbox": [20, 24, 61, 33],
    }]

"""Synthetic checks for displaced-layer review. No OCR installation required."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from parsecore.ocr import RapidOcrEngineAdapter
from parsecore.parsers import PdfTextParser, _PageLayout, _attach_page_layout_metadata
from parsecore.pdf_region_review import review_displaced_regions


def fixture():
    raster = Image.new("RGB", (150, 100), "white")
    ImageDraw.Draw(raster).rectangle((20, 24, 60, 32), fill="black")
    sharp = raster.resize((450, 300), Image.Resampling.NEAREST)
    page = SimpleNamespace(
        width=150, height=100, images=[], edges=[],
        to_image=Mock(return_value=SimpleNamespace(original=sharp)),
    )
    target = dict(bbox=[10, 20, 110, 36], reason="unrecovered_text")
    line = dict(bbox=[15, 22, 140, 34], text="Section A", confidence=.96, source_kind="pdf_ocr_fallback")
    return page, raster, [target], [line], [], Mock(return_value=([("Section A", .97)], .01)), .5


def test_full_coverage_requires_corroboration_at_every_pixel():
    for change in ("ok", "low", "alternate", "dot", "weak", "conflict", "unavailable", "table"):
        args = fixture()
        page, _, failed, lines, tables, recognize, _ = args
        if change == "low":
            recognize.return_value = ([("Section A", .55)], .01)
        if change == "alternate":
            recognize.return_value = ([("Section B", .99)], .01)
        if change == "dot":
            page.to_image.return_value.original.putpixel((32, 72), (254, 254, 254))
        if change == "weak":
            lines[0]["confidence"] = .7
        if change == "conflict":
            lines[0]["review_reason"] = "ocr_text_conflict"
        if change == "unavailable":
            recognize.side_effect = ValueError()
        if change == "table":
            tables.append([10, 20, 11, 22])
        evidence, extra = review_displaced_regions(*args)
        assert not extra
        if change == "ok":
            assert not failed and evidence[0]["reason"] == "verified_line_coverage"
            assert evidence[0]["line_bboxes"] == [tuple(lines[0]["bbox"])]
        else:
            assert not evidence and failed[0]["reason"] == "unrecovered_text"
            assert failed[0]["region_reason"] == {
                "dot": "uncovered_ink", "table": "masked_table",
            }.get(change, "line_not_confirmed")


def test_rule_must_be_native_continuous_and_match_both_renders():
    for change in ("ok", "broken", "extra_ink", "no_vector", "image"):
        args = fixture()
        page, raster, failed, lines, _, _, _ = args
        lines[0]["bbox"] = [5, 60, 80, 72]
        raster.paste("white", (0, 0, 150, 100))
        ImageDraw.Draw(raster).line((30, 0, 30, 99), fill="black")
        if change != "no_vector":
            page.edges = [dict(x0=30, x1=30, top=0, bottom=100,
                               object_type="line", width=0, height=100)]
        if change == "image":
            page.images.append(dict(x0=10, top=0, x1=60, bottom=90))
        sharp = raster.resize((450, 300), Image.Resampling.NEAREST)
        if change == "broken":
            raster.putpixel((30, 50), (255, 255, 255))
        if change == "extra_ink":
            sharp.putpixel((110, 90), (0, 0, 0))
        page.to_image.return_value.original = sharp
        evidence, extra = review_displaced_regions(*args)
        assert not extra
        if change == "ok":
            assert not failed and evidence[0]["reason"] == "verified_rules"
        else:
            assert failed and not evidence
            if change == "image":
                assert failed[0]["region_reason"] == "image_overlap"


def test_isolated_missing_row_needs_two_stable_local_readings():
    for change in ("ok", "disagree", "clipped", "weak", "picture"):
        args = fixture()
        page, raster, failed, lines, _, recognize, _ = args
        lines[0]["bbox"] = [5, 60, 80, 72]
        if change == "clipped":
            raster.putpixel((10, 24), (0, 0, 0))
        if change == "disagree":
            recognize.side_effect = [([("alpha", .99)], .01), ([("beta", .99)], .01)]
        if change == "weak":
            recognize.return_value = ([("alpha", .8)], .01)
        if change == "picture":
            page.images = [dict(x0=2, top=2, x1=110, bottom=90)]
        evidence, extra = review_displaced_regions(*args)
        if change == "ok":
            assert not failed and evidence[0]["reason"] == "recovered_text"
            assert extra[0]["text"] == "Section A"
            assert extra[0]["bbox"] == (10, 20, 110, 36)
        else:
            assert failed and not evidence and not extra


def test_page_entry_preserves_visible_recovery_and_provenance():
    page, raster, _, _, _, recognize, _ = fixture()
    cid = "(cid:7)" * 8
    page.chars = [{"text": "(cid:7)"}] * 16
    page.extract_text_lines = lambda: [
        dict(text=cid, x0=10, x1=110, top=y, bottom=y + 16) for y in (20, 130)
    ]
    page.to_image.side_effect = [SimpleNamespace(original=raster),
                                 SimpleNamespace(original=page.to_image.return_value.original)]
    engine = RapidOcrEngineAdapter(SimpleNamespace(text_recognizer=recognize))
    parser = PdfTextParser(media_types=["application/pdf"], extensions=[".pdf"])
    existing = [[[[12, 70], [86, 70], [86, 80], [12, 80]], "Summary", .99]]
    with patch.object(parser, "_ensure_pdf_ocr_engine", return_value=(engine, None, 0)), patch.object(
        RapidOcrEngineAdapter, "__call__", return_value=(existing, {}),
    ):
        text, _, error, timings = parser._maybe_recover_page_with_ocr(page, [], 1, cid + "\n" + cid)
    assert not error and text.split() == ["Section", "A", "Summary"]
    assert timings.verified_native_lines == [] and not timings.ocr_region_failures
    assert timings.ocr_region_evidence[0]["reason"] == "recovered_text"
    metadata = {}
    _attach_page_layout_metadata(metadata, _PageLayout(
        page_number=1, width=150, height=100, ocr_region_evidence=timings.ocr_region_evidence,
    ))
    assert metadata["ocr_region_evidence"] == timings.ocr_region_evidence

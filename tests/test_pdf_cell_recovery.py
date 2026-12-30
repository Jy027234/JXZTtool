"""Sparse cell review must not silently adopt a guessed value."""
from unittest.mock import Mock

from PIL import Image, ImageDraw

from parsecore.pdf_cell_recovery import inspect_cell
from parsecore.models import Block, BlockType
from parsecore.validation import validate_run


def ruled():
    img = Image.new("RGB", (160, 80), "white")
    ImageDraw.Draw(img).rectangle((0, 0, 159, 79), outline="black", width=2)
    return img


def test_only_continuous_edges_may_be_blank():
    img = ruled()
    recognize = Mock()
    assert inspect_cell(img, recognize, .5)["status"] == "visually_empty"
    for line in ((40, 40, 60, 40), (1, 32, 159, 32), (72, 55, 72, 55)):
        img = ruled()
        ImageDraw.Draw(img).line(line, fill="black")
        assert inspect_cell(img, recognize, .5)["status"] != "visually_empty"
    recognize.assert_not_called()


def test_repeat_reads_require_same_single_glyph_and_keep_zero():
    img = ruled()
    ImageDraw.Draw(img).ellipse((60, 20, 80, 50), outline="black", width=3)

    def read(crops):
        assert len(crops) == 9
        return [("", .1)] * 3 + [("000", .91)] * 3 + [("00000", .87)] * 3, None

    assert inspect_cell(img, read, .5)["candidate"] == "0"
    assert inspect_cell(img, read, .95)["status"] == "insufficient_confidence"
    conflicting = Mock(return_value=([("8", .87), ("0", .99), ("0", .99)], None))
    assert inspect_cell(img, conflicting, .5) == {"status": "conflict"}


def test_cell_review_prevents_publication():
    for key, entry in [
        ("ocr_unresolved_cells", {"status": "candidate", "candidate": "0"}),
        ("native_cell_review", {"status": "needs_review"}),
    ]:
        block = Block("t", "s", BlockType.TABLE, "Row Count", {"page": 1, key: [entry]})
        assert validate_run(blocks=[block], required_artifacts=()).status.value == "needs_review"


def test_narrow_region_retry_keeps_page_coordinates_and_drops_padding():
    from types import SimpleNamespace
    from parsecore.ocr import RapidOcrEngineAdapter
    from parsecore.parsers import _extract_ocr_region_lines, _OcrStageTimings

    class Local(RapidOcrEngineAdapter):
        def __call__(self, array, **kwargs):
            if array.shape[0] == 20:
                return [], {}
            assert array.shape[:2] == (32, 212)
            return [
                [[[6, 5], [206, 5], [206, 26], [6, 26]], "Body", .99],
                [[[0, 0], [5, 0], [5, 4], [0, 4]], "Margin", .99],
            ], {}

    image = Image.new("RGB", (200, 20), "white")
    page = SimpleNamespace(width=400, height=600, crop=Mock())
    page.crop.return_value.to_image.return_value.original = image
    timings = _OcrStageTimings()
    records, error = _extract_ocr_region_lines(
        page, bbox=(10, 30, 110, 40), engine=Local(object()), resolution=144,
        confidence_threshold=.5, merge_line_gap_ratio=1, timings=timings,
    )
    assert error is None and records == timings.ocr_lines
    assert [r["text"] for r in records] == ["Body"]
    assert records[0]["bbox"] == (10, 30, 110, 40)

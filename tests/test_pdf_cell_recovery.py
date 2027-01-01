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
        page, bbox=(10, 30, 110, 40), engine=Local(object()), resolution=110,
        confidence_threshold=.5, merge_line_gap_ratio=1, timings=timings,
    )
    assert error is None and records == timings.ocr_lines
    assert [r["text"] for r in records] == ["Body"]
    assert records[0]["bbox"] == (10, 30, 110, 40)


def test_blank_requires_second_render_and_never_drops_a_disagreement():
    from types import SimpleNamespace
    from parsecore.pdf_cell_recovery import verify_visual_blanks

    page = SimpleNamespace(page_number=1, width=400, height=600)
    source = SimpleNamespace(rotation=0, rect=page, get_pixmap=Mock())
    for document, ink, expected in ((None, False, False), ([source], True, False), ([source], False, True)):
        image = ruled()
        if ink:
            ImageDraw.Draw(image).point((12, 10), fill="black")
        source.get_pixmap.return_value = SimpleNamespace(
            width=image.width, height=image.height, samples=image.tobytes()
        )
        item = {"bbox": (1, 1, 33, 17), "row_index": 2, "col_index": 1}
        table = SimpleNamespace(visual_blanks=[item], unresolved_cells=[])
        verify_visual_blanks(document, page, table)
        assert bool(table.visual_blanks) is expected
        assert bool(table.unresolved_cells) is not expected
        assert (table.visual_blanks or table.unresolved_cells)[0]["row_index"] == 2


def test_frame_requires_both_renders_vector_lines_and_a_matching_image_seam():
    from types import SimpleNamespace

    import pytest

    from parsecore.pdf_cell_recovery import verify_visual_blanks

    pdf = pytest.importorskip("pymupdf")
    box = (0, 0, 32, 16)
    frame = ruled()
    ImageDraw.Draw(frame).line((0, 2, 127, 2), fill="black")
    assert inspect_cell(frame, None, 0)["status"] == "ink_present"
    for variant in ("frame", "dot", "edge_dot", "glyph", "seam", "ruling", "secondary", "conflict"):
        first = frame.copy()
        if variant == "dot":
            ImageDraw.Draw(first).point((22, 18), fill=(254, 254, 254))
        if variant == "edge_dot":
            ImageDraw.Draw(first).point((20, 3), fill="black")
        borders = [(-1, -.5, 33, .5), (-1, 15.5, 33, 16.5),
                   (-.5, -1, .5, 17), (31.5, -1, 32.5, 17)]
        paths = [{"type": "f", "rect": pdf.Rect(r), "items": [("re",)]} for r in borders]
        seam = 20 if variant == "seam" else 25.6
        text = [{"chars": [(49, 1, (9, 9), (8, 5, 10, 9))]}] if variant == "glyph" else []
        page = SimpleNamespace(page_number=1, width=32, height=16,
                               to_image=Mock(return_value=SimpleNamespace(original=first)))
        source = SimpleNamespace(
            rect=page, rotation=0, get_texttrace=Mock(return_value=text),
            get_drawings=Mock(return_value=paths[:-1] if variant == "ruling" else paths),
            get_image_info=Mock(return_value=[{"bbox": (-20, -10, seam, 24)}]),
            get_pixmap=Mock(return_value=SimpleNamespace(width=160, height=80, samples=frame.tobytes())),
        )
        item = dict(bbox=box, reason="empty_ocr_text", status="edge_or_rule")
        if variant == "secondary":
            item["secondary_candidate"] = "0"
        if variant == "conflict":
            item["cell_evidence"] = "secondary_conflict"
        table = SimpleNamespace(visual_blanks=[], unresolved_cells=[item])
        verify_visual_blanks([source], page, table)
        assert bool(table.unresolved_cells) == (variant != "frame"), variant
        assert bool(table.visual_blanks) == (variant == "frame"), variant
        if table.visual_blanks:
            assert table.visual_blanks[0]["blank_basis"] == "seamed_vector_frame"

"""Image-only PDF integration with deterministic, slightly misaligned OCR boxes."""

from io import BytesIO
import json
from unittest.mock import Mock, patch

import pytest

from parsecore.models import BlockType, ParseRequest
from parsecore.config import OcrProviderSettings
from parsecore.parsers import PdfTextParser
from parsecore.pdf_scan_layout import column_groups, grid_cells, ruled_grid

Image = pytest.importorskip("PIL.Image")
ImageDraw = pytest.importorskip("PIL.ImageDraw")
pytest.importorskip("numpy")
pytest.importorskip("pdfplumber")
pytest.importorskip("pypdf")


class MemoryPdf(BytesIO):
    def __fspath__(self):
        return "synthetic.pdf"


def _box(x, y, text, width=75, score=0.95):
    return [[(x, y), (x + width, y), (x + width, y + 14), (x, y + 14)], text, score]


def _parse(image, boxes, *, reading_order=True):
    data = BytesIO()
    image.save(data, format="PDF", resolution=72)
    parser = PdfTextParser(
        media_types=["application/pdf"], extensions=[".pdf"],
        options={"post_process": {
            "dual_channel": True, "ocr_bad_pages": True, "ocr_render_resolution": 72,
            "layout_reading_order": reading_order, "parse_cache": False, "ocr_cache": False,
        }},
    )
    engine = Mock(return_value=(boxes, []))
    parser._ensure_pdf_ocr_engine = Mock(return_value=(engine, None, 0.0))
    cache = parser._ocr_cache = Mock(enabled=True)
    cache.get_entry.return_value = None

    def save_cache(*, text, lines, **_):
        cache.get_entry.return_value = json.loads(json.dumps({"text": text, "lines": lines}))

    cache.put.side_effect = save_cache

    def parse():
        blocks = parser.parse(ParseRequest(
            doc_id="scan", file_path=MemoryPdf(data.getvalue()), media_type="application/pdf",
        ))
        return [b for b in blocks if b.type != BlockType.TITLE]

    fresh = parse()
    cached = parse()
    engine.assert_called_once()
    assert [b.content for b in fresh] == [b.content for b in cached]
    assert all(b.metadata["ocr_acceptance_reason"] == "cache_hit" for b in cached)
    return fresh, cached


def test_scan_reads_each_column_in_full_between_title_and_footer():
    image = Image.new("RGB", (400, 500), "white")
    boxes = [_box(40, 12, "Full width title", 280), _box(24, 450, "Footer label")]
    for i in range(6):
        boxes.extend([_box(30, 72 + 50 * i, f"Left {i}"),
                      _box(240, 70 + 50 * i, f"Right {i}")])
    for blocks in _parse(image, boxes):
        assert [b.content for b in blocks] == [
            "Full width title", *["\n".join(f"{side} {i}" for i in range(6))
                                  for side in ("Left", "Right")], "Footer label",
        ]
        assert all(b.metadata["column_count_hint"] == 2 for b in blocks)
        assert [line["text"] for b in blocks for line in b.metadata["lines"]] == [
            s for b in blocks for s in b.content.splitlines()
        ]
    for blocks in _parse(image, boxes, reading_order=False):
        assert all(b.metadata["column_count_hint"] == 1 for b in blocks)


def _grid():
    image = Image.new("RGB", (400, 500), "white")
    draw = ImageDraw.Draw(image)
    draw.line((10, 55, 390, 55), fill="black")
    for x in (20, 160, 260, 380):
        draw.line((x, 100, x, 400), fill="black", width=2)
    for y in range(100, 401, 75):
        draw.line((20, y, 380, y), fill="black", width=2)
    return image


def test_ruled_scan_preserves_blank_cells_line_evidence_and_page_order():
    boxes = [_box(20, 20, "Head"), _box(25, 450, "Tail")]
    for i in range(4):
        y = 125 + 75 * i
        boxes.extend([_box(32, y, f"Part {i}"), _box(280, y - 3, "Open"),
                      _box(180, y + 2, str(i), 24, score=0.2 if i == 2 else 0.95)])
    for blocks in _parse(_grid(), boxes):
        head, table, tail = blocks
        assert (head.content, tail.content) == ("Head", "Tail")
        assert table.type == BlockType.TABLE
        assert table.metadata["cells"] == [
            [f"Part {i}", "" if i == 2 else str(i), "Open"] for i in range(4)
        ]
        assert table.content.splitlines()[2] == "Part 2\t\tOpen"
        assert len(table.metadata["lines"]) == 11
        for line in table.metadata["lines"]:
            assert table.metadata["cells"][line["row_index"]][line["col_index"]] == line["text"]
            assert line["confidence"] == 0.95 and line["page_number"] == 1


def test_ambiguous_or_open_grids_are_not_promoted():
    image = _grid()
    xs, ys = ruled_grid(image)
    records = [{"bbox": (45, y, 85, y + 10), "text": "A"} for y in (130, 205, 280)]
    records.extend({"bbox": (175, y, 215, y + 10), "text": "B"} for y in (130, 205, 280))
    assert grid_cells(records, xs, ys)
    records.append({"bbox": (245, 355, 310, 370), "text": "Straddles rule"})
    assert grid_cells(records, xs, ys) is None
    ImageDraw.Draw(image).rectangle((159, 185, 162, 240), fill="white")
    assert ruled_grid(image) is None
    assert column_groups([{"bbox": (x, y, x + 30, y + 20)} for y in range(20, 400, 60)
                          for x in (20, 260)], 400, 500) is None


def _native_table(engine, *, enabled=True, provider="rapidocr"):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, NameObject

    # Real vector cell boxes with an empty row. Only the text decoder is
    # replaced to simulate damaged embedded font mappings.
    data = MemoryPdf()
    pdf = PdfWriter()
    page = pdf.add_blank_page(width=350, height=400)
    rules = [f"{x} 100 m {x} 300 l S" for x in (25, 150, 325)]
    rules += [f"25 {y} m 325 {y} l S" for y in (100, 150, 200, 250, 300)]
    stream = DecodedStreamObject()
    stream.set_data("\n".join(rules).encode("ascii"))
    page[NameObject("/Contents")] = pdf._add_object(stream)
    pdf.write(data)
    data.seek(0)
    parser = PdfTextParser(
        media_types=["application/pdf"], extensions=[".pdf"],
        options={"post_process": {"dual_channel": True, "ocr_bad_pages": True,
                                  "parse_cache": False, "ocr_cache": False}},
        ocr_provider_settings=OcrProviderSettings(enabled=True, provider=provider),
    )
    parser._ensure_pdf_ocr_engine = Mock(return_value=(engine, None, 0.0))
    decoded = [["Name", "(cid:22)"], ["", ""], ["\ufffd", "\ue446"], ["Zero", "0"]]
    with patch("parsecore.parsers._pdf_table_cells", return_value=decoded):
        blocks = parser.parse(ParseRequest(
            doc_id="native", file_path=data, media_type="application/pdf",
            options={} if enabled else {"enable_ocr": False},
        ))
    return next(b for b in blocks if b.type == BlockType.TABLE)


def test_native_cells_recover_only_broken_values_with_original_row_boxes():
    engine = Mock(side_effect=[
        ([_box(10, 10, "Result")], []), ([_box(10, 10, "Item")], []),
        ([_box(10, 10, "Uncertain", score=0.18)], []),
    ])
    table = _native_table(engine)
    assert engine.call_count == 3
    assert table.metadata["cells"] == [["Name", "Result"], ["Item", ""], ["Zero", "0"]]
    assert [(r["row_index"], r["col_index"]) for r in table.metadata["lines"]] == [(0, 1), (1, 0)]
    assert table.metadata["lines"][1]["bbox"][1] > 200
    missing, = table.metadata["ocr_unresolved_cells"]
    assert (missing["row_index"], missing["col_index"]) == (1, 1)
    assert tuple(missing["bbox"]) == (150, 200, 325, 250)


@pytest.mark.parametrize("options", [{"enabled": False}, {"provider": "remote-http"}])
def test_table_recovery_obeys_ocr_opt_out_and_never_requests_remote_cells(options):
    engine = Mock()
    table = _native_table(engine, **options)
    engine.assert_not_called()
    assert table.metadata["cells"][0][1] == "(cid:22)"


def test_native_cell_words_follow_rows_before_assigning_line_ids():
    engine = Mock(side_effect=[
        ([_box(140, 8, "right"), _box(10, 10, "left"),
          _box(130, 32, "version"), _box(10, 35, "next")], []),
        ([_box(10, 8, "separate")], []), ([], []),
    ])
    table = _native_table(engine)
    assert table.metadata["cells"][0][1] == "left right next version"
    lines = table.metadata["lines"]
    assert [line["text"] for line in lines] == ["left", "right", "next", "version", "separate"]
    assert [line["line_index"] for line in lines] == [1, 2, 3, 4, 1]
    assert len({line["line_id"] for line in lines}) == 5
    assert lines[0]["bbox"][0] < lines[1]["bbox"][0]
    assert lines[1]["bbox"][3] < lines[2]["bbox"][1]


@pytest.mark.parametrize("first,second", [
    (_box(40, 8, "top"), _box(10, 9, "overlap")),
    (_box(130, 8, "top"), _box(10, 18, "lower")),
    (_box(130, 8, "\u05e9\u05dc\u05d5\u05dd"), _box(10, 10, "\u05e2\u05d5\u05dc\u05dd")),
])
def test_ambiguous_or_rtl_cell_words_keep_existing_order(first, second):
    engine = Mock(side_effect=[([first, second], []), ([], []), ([], [])])
    assert _native_table(engine).metadata["cells"][0][1] == first[1] + " " + second[1]

@pytest.mark.parametrize("left,right,changed", [
    ("A17", "B21", True), ("1", "11", True), ("Part", "21", False), ("A7", "B7", False),
])
def test_cell_number_sequence_changes_require_review_without_leaking_values(left, right, changed):
    from parsecore.recognition_review import recognition_items

    engine = Mock(side_effect=[
        ([_box(140, 8, right), _box(10, 10, left)], []),
        ([_box(10, 10, "Next")], []), ([_box(10, 10, "Last")], []),
    ])
    table = _native_table(engine)
    assert table.metadata["cells"][0][1] == f"{left} {right}"
    items = recognition_items([table])
    if not changed:
        assert not items
        return
    note, = table.metadata["ocr_unresolved_cells"]
    assert note["original"] == f"{right} {left}"
    assert note["candidate"] == f"{left} {right}"
    item, = items
    assert item["code"] == "ocr_unresolved_cell"
    assert item["cell_detail"] == "numeric_order_changed"
    assert (item["row_index"], item["col_index"]) == (0, 1)
    assert tuple(item["bbox"]) == (150, 100, 325, 150)
    assert "candidate" not in item and "original" not in item

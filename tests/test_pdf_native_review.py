"""Synthetic checks for clipping and repeated leaders in native PDF cells."""

import pytest

from parsecore.pdf_native_review import _compare, review_native_cells


def glyphs(text, *, start=1, advance=5):
    return [
        dict(text=c, x0=start + i * advance, x1=start + i * advance + 5,
             top=1, bottom=10, doctop=1, size=9, upright=True,
             origin=(start + i * advance, 9))
        for i, c in enumerate(text)
    ]


def test_clipping_only_changes_matching_cell():
    first = glyphs("AB")
    second = glyphs("C", start=45)
    cells = [["AB", "D"]]
    notes = _compare([[(0, 0, 40, 20), (40, 0, 80, 20)]], cells,
                     first + second, first[:1] + second, first + second)
    assert cells == [["A", "D"]]
    assert notes == [{"row_index": 0, "col_index": 0, "status": "clip_applied"}]


def test_different_unclipped_digits_stay_unresolved():
    cells = [["19"]]
    full = glyphs("11")
    notes = _compare([[(0, 0, 40, 20)]], cells, full, full[:1], full)
    assert cells == [["19"]]
    assert notes[0]["status"] == "needs_review"


def test_no_reader_and_garbled_text_are_not_replaced():
    cells = [["(cid:7)"]]
    boxes = [[(0, 0, 80, 20)]]
    assert review_native_cells(None, None, boxes, cells) == []
    full = glyphs("(cid:7)")
    assert _compare(boxes, cells, full, [], full) == []
    assert cells == [["(cid:7)"]]


@pytest.mark.parametrize("advance,changed", [(2, True), (5, False)])
def test_leader_requires_overlapping_glyphs(advance, changed):
    native = "A........B"
    restored = "A..........B"
    cells = [[native]]
    full = glyphs(restored, advance=advance)
    notes = _compare([[(0, 0, 80, 20)]], cells, full, full, glyphs(native, advance=advance))
    assert bool(notes) == changed
    assert cells == [[restored if changed else native]]


def test_leader_cannot_move_decimal_point():
    original = "3.5........"
    cells = [[original]]
    full = glyphs("35.........", advance=2)
    assert not _compare([[(0, 0, 80, 20)]], cells, full, full, glyphs(original, advance=2))
    assert cells == [[original]]


def test_layout_preserves_source_row_for_hidden_text(tmp_path):
    pdf = pytest.importorskip("pymupdf")
    from parsecore.parsers import _extract_pdfplumber_layout

    path = tmp_path / "clip.pdf"
    with pdf.open() as document:
        page = document.new_page(width=200, height=200)
        for x in (20, 100, 180):
            page.draw_line((x, 20), (x, 140))
        for y in (20, 60, 100, 140):
            page.draw_line((20, y), (180, y))
        for x, y, text in [(30, 40, "One"), (110, 40, "Two"), (30, 120, "Three")]:
            page.insert_text((x, y), text)
        page.insert_text((30, 80), "Hidden")
        ref = page.get_contents()[-1]
        document.update_stream(ref, b"q 110 110 30 20 re W n\n" + document.xref_stream(ref) + b"\nQ")
        document.save(path)
    layout = _extract_pdfplumber_layout(
        str(path), min_rows=2, min_cols=2, layout_reading_order_enabled=False,
    )
    table = layout[0].tables[0]
    assert table.cells == [["One", "Two"], ["Three", ""]]
    assert table.native_notes == [
        {"source_row_index": 1, "row_index": None, "col_index": 0, "status": "clip_applied"}
    ]


@pytest.mark.parametrize("value,case,exclude", [
    ("X", "clip", True), ("X", "visible", False), ("X", "dot", False),
    ("9", "clip", False), ("XY", "clip", False), ("X", "numeric_neighbor", False),
])
def test_only_remove_isolated_fully_clipped_body_letter(tmp_path, value, case, exclude):
    pdf = pytest.importorskip("pymupdf")
    pytest.importorskip("pdfplumber")
    from parsecore.models import BlockType, ParseRequest
    from parsecore.parsers import PdfTextParser

    path = tmp_path / "clipped-body.pdf"
    with pdf.open() as doc:
        page = doc.new_page(width=300, height=400)
        page.insert_text((30, 40), "Body 5" if case == "numeric_neighbor" else "Body")
        page.insert_text((75, 40), value)
        if case != "visible":
            ref = page.get_contents()[-1]
            doc.update_stream(ref, b"q 160 260 40 40 re W n\n" + doc.xref_stream(ref) + b"\nQ")
        if case == "dot":
            page.draw_circle((78, 36), 1, fill=(0, 0, 0))
        for x in (20, 120, 220):
            page.draw_line((x, 60), (x, 140))
        for y in (60, 100, 140):
            page.draw_line((20, y), (220, y))
        for x, y, cell in [(30, 80, "A"), (130, 80, "B"), (30, 120, "C"), (130, 120, "D")]:
            page.insert_text((x, y), cell)
        page.insert_text((30, 180), "Footer")
        doc.save(path)
    parser = PdfTextParser(media_types=["application/pdf"], extensions=[".pdf"],
                           options={"post_process": {"dual_channel": True, "ocr_bad_pages": False}})
    blocks = parser.parse(ParseRequest(doc_id="synthetic", file_path=str(path), media_type="application/pdf"))
    body, grid, footer = [b for b in blocks if b.type != BlockType.TITLE]
    assert grid.type == BlockType.TABLE and grid.metadata["cells"] == [["A", "B"], ["C", "D"]]
    assert footer.content == "Footer" and "Body" in body.content
    assert (value not in body.content) == exclude
    assert ("native_body_clip" in body.metadata) == exclude
    if exclude:
        note = body.metadata["native_body_clip"]
        assert note["original"] == value and note["source_page"] == 1 and note["independent_render"]

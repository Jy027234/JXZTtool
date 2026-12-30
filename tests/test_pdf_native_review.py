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

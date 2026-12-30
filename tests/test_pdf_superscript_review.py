"""Only aligned accessibility conflicts should put native exponents under review."""

import pytest

from parsecore.models import ParseRequest
from parsecore.parsers import PdfTextParser
from parsecore.pdf_native_review import _symbol_conflicts
from parsecore.validation import validate_run


def _glyphs(text):
    return [
        dict(text=c, origin=(x, 12), x0=x, top=3, x1=x + 5, bottom=14)
        for x, c in enumerate(text)
    ]


@pytest.mark.parametrize("value, replacement", [
    ("m²", "m²"), ("m³", "m3"), ("12", "1+"), ("x²", "xA"), ("x²", "x\ufffd"),
    ("x²", "x++"), ("x²", "x"),
])
def test_normal_units_digits_and_unaligned_spans_are_not_reinterpreted(value, replacement):
    native = _glyphs(value)
    assert not _symbol_conflicts(value, native, native, _glyphs(replacement))


def test_moved_and_overprinted_glyphs_are_not_evidence():
    native, actual = _glyphs("x²"), _glyphs("x+")
    actual[1]["origin"] = (42, 12)
    assert not _symbol_conflicts("x²", native, native, actual)
    for glyphs in (native, actual):
        glyphs[1]["origin"] = glyphs[0]["origin"]
    assert not _symbol_conflicts("x²", native, native, actual)


def test_repeated_symbols_keep_offsets_in_original_cell():
    native = _glyphs("²²")
    conflicts = _symbol_conflicts("²\n²", native, native, _glyphs("++"))
    assert [g["char_index"] for g in conflicts] == [0, 2]
    assert [g["bbox"] for g in conflicts] == [[0, 3, 5, 14], [1, 3, 6, 14]]


def test_pdf_parser_preserves_exponent_and_routes_conflict_to_review(tmp_path):
    pdf = pytest.importorskip("pymupdf")
    path = tmp_path / "exponents.pdf"
    with pdf.open() as document:
        page = document.new_page(width=200, height=160)
        for x in (20, 100, 180):
            page.draw_line((x, 20), (x, 140))
        for y in (20, 60, 100, 140):
            page.draw_line((20, y), (180, y))
        for x, y, text in [(30, 40, "Area"), (110, 40, "Mark"), (30, 80, "m²")]:
            page.insert_text((x, y), text)
        page.insert_text((110, 80), "³")
        ref = page.get_contents()[-1]
        document.update_stream(
            ref, b"/Span << /ActualText <FEFF002B> >> BDC\n" + document.xref_stream(ref) + b"\nEMC",
        )
        document.save(path)
    parser = PdfTextParser(media_types=["application/pdf"], extensions=[".pdf"])
    request = ParseRequest("test", str(path), options={"post_process": {"dual_channel": True}})
    blocks = parser.parse(request)
    table, = [block for block in blocks if block.type == "table"]
    assert table.metadata["cells"][1] == ["m²", "³"]
    note, = table.metadata["native_cell_review"]
    assert note["status"] == "needs_review"
    assert note["candidate_source"] == "ActualText"
    assert (note["row_index"], note["source_row_index"], note["col_index"]) == (1, 1, 1)
    glyph, = note["glyph_conflicts"]
    assert (glyph["original"], glyph["candidate"]) == ("³", "+")
    assert 100 < glyph["bbox"][0] < 180
    assert "native_cell_ambiguous" in table.metadata["quality_flags"]
    assert validate_run(blocks=blocks, required_artifacts=()).status.value == "needs_review"

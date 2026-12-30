"""Exercise native PDF layout with synthetic line backgrounds and sparse grids."""

import pytest

from parsecore.models import BlockType, ParseRequest
from parsecore.parsers import PdfTextParser
from parsecore.pdf_table_structure import is_indented_prose


def _parse(path):
    parser = PdfTextParser(
        media_types=["application/pdf"],
        extensions=[".pdf"],
        options={"post_process": {"dual_channel": True, "ocr_bad_pages": False}},
    )
    return parser.parse(ParseRequest(
        doc_id="synthetic", file_path=str(path), media_type="application/pdf",
    ))


@pytest.mark.parametrize("mode", ["plain", "border", "rule", "tinted"])
def test_indented_backgrounds_preserve_text_and_visible_tables(tmp_path, mode):
    pdf = pytest.importorskip("pymupdf")
    plumber = pytest.importorskip("pdfplumber")
    path = tmp_path / "indents.pdf"
    texts = [f"Line {i} of the continuous paragraph" for i in range(6)]
    with pdf.open() as doc:
        page = doc.new_page(width=360, height=300)
        for i, text in enumerate(texts):
            left = 42 if i in (0, 3) else 24
            top = 60 + i * 18
            page.draw_rect(
                (left, top, 310, top + 18),
                color=(0, 0, 0) if mode == "border" else None,
                fill=(1, 1, 0) if mode == "tinted" else (1, 1, 1),
            )
            # A redundant close-path after re turns a rectangle into a curve in pdfminer.
            ref = page.get_contents()[-1]
            doc.update_stream(ref, doc.xref_stream(ref).replace(b"re\nh\n", b"re\n"))
            page.insert_text((left + 1, top + 13), text)
        if mode == "rule":
            page.draw_line((24, 96), (310, 96))
        doc.save(path)
    with plumber.open(path) as doc:
        page = doc.pages[0]
        table, = page.find_tables()
        boxes = [r.cells for r in table.rows]
        assert len(boxes) == 6 and all(len(r) == 2 for r in boxes)
        assert is_indented_prose(page, boxes, table.extract()) == (mode == "plain")

    blocks = _parse(path)
    tables = [b for b in blocks if b.type == BlockType.TABLE]
    if mode != "plain":
        assert len(tables) == 1
        return
    assert not tables
    paragraphs = [b for b in blocks if b.type == BlockType.PARAGRAPH]
    assert " ".join(" ".join(b.content for b in paragraphs).split()) == " ".join(texts)
    assert all(b.metadata["page"] == 1 for b in paragraphs)
    lines = [line for b in paragraphs for line in b.metadata["lines"]]
    assert [line["text"] for line in lines] == texts
    assert all(line["bbox"] and line["source_kind"] == "pdf_native_text" for line in lines)


def test_sparse_grid_is_preserved_when_each_row_has_one_value(tmp_path):
    pdf = pytest.importorskip("pymupdf")
    pytest.importorskip("pdfplumber")
    path = tmp_path / "sparse.pdf"
    with pdf.open() as doc:
        page = doc.new_page(width=360, height=300)
        for i in range(4):
            top = 60 + i * 20
            for left in (20, 160):
                page.draw_rect((left, top, left + 140, top + 20), color=None, fill=(1, 1, 1))
            page.insert_text((25 + (i % 2) * 140, top + 14), f"Value {i}")
        doc.save(path)
    table, = [b for b in _parse(path) if b.type == BlockType.TABLE]
    assert table.metadata["cells"] == [
        ["Value 0", ""], ["", "Value 1"], ["Value 2", ""], ["", "Value 3"],
    ]


def test_whole_page_ocr_cannot_silently_replace_recovered_native_prose():
    from parsecore.pdf_table_structure import reconcile_prose

    rows = [((5, 10, 95, 20), "unit A"), ((5, 20, 95, 30), "unit B")]
    lines = [dict(text="unit C", bbox=(6, 11, 94, 19), confidence=0.99),
             dict(text="unit B", bbox=(6, 21, 94, 29))]
    failures = []
    assert reconcile_prose(rows, lines, failures)
    assert [line["text"] for line in lines] == ["unit A", "unit B"]
    assert lines[0]["review_candidate"] == "unit C"
    assert lines[0]["review_reason"] == "native_ocr_conflict"
    assert lines[0]["candidate_confidence"] == 0.99 and "confidence" not in lines[0]
    assert "review_candidate" not in lines[1]
    assert not failures
    assert not reconcile_prose(rows, [lines[1], lines[1]], failures)
    assert [f["bbox"] for f in failures] == [list(box) for box, _ in rows]

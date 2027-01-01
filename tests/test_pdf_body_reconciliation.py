from types import SimpleNamespace

from parsecore.models import Block, BlockType
from parsecore.parsers import (
    _apply_verified_numbers, _insert_gap_lines, _isolate_background_lines,
    _retain_unassigned_reviews,
)
from parsecore.pdf_ocr_conflicts import group_fragment_evidence
from parsecore.recognition_review import recognition_items


def test_gap_insert_keeps_existing_order_and_rejects_unclear_placement():
    lines = [dict(text="same", bbox=[0, y, 20, y + 4]) for y in (0, 16, 24)]
    extra = dict(text="added", bbox=[0, 7, 20, 12])
    text = "same same\n\nsame"
    corrected, records = _insert_gap_lines(text, lines, [extra])
    assert corrected == "same\n\nadded\n\nsame\n\nsame"
    assert records == [lines[0], extra, *lines[1:]]
    assert _insert_gap_lines(text, lines, [extra, extra]) is None
    assert _insert_gap_lines("different", lines, [extra]) is None
    assert _insert_gap_lines(text, lines, [dict(extra, bbox=[0, 1, 20, 3])]) is None


def test_numeric_repair_is_bound_to_line_and_reopens_if_not_located():
    line = dict(text="A10", review_reason="ocr_numeric_conflict", review_candidate="A70",
                numeric_native_verified=True, line_id="l2", confidence=.75, bbox=[0, 1, 20, 3])
    lines = [dict(text="A10"), line]
    assert _apply_verified_numbers("other A10", lines) == "other A10"
    assert line.get("review_reason")
    assert _apply_verified_numbers("A10 A10", lines) == "A10 A70"
    assert (line["text"], line["ocr_original"], line["ocr_original_confidence"]) == ("A70", "A10", .75)
    assert "review_reason" not in line
    layout = SimpleNamespace(ocr_lines=lines)
    _retain_unassigned_reviews(layout, [[]])
    assert layout.unassigned_ocr_reviews[0]["review_reason"] == "ocr_numeric_conflict"


def test_only_corroborated_disagreements_are_isolated_and_every_vote_remains():
    layouts = []
    for n, (value, angle) in enumerate([("A", 45), ("B", 45), ("A", 45), ("A", None),
                                        ("A", -45), ("A", -45), ("A", -45)], 1):
        row = dict(text=value, line_id=f"p{n}:2", page_number=n, review_reason="ocr_unconfirmed_fragment",
                   _fragment_patch="a" * 64, _background_angle=angle, bbox=[1, 2, 3, 4])
        layouts.append(SimpleNamespace(page_number=n, ocr_lines=[dict(text="A"), row, dict(text="end")],
                                       text_without_tables=f"A {value}\n\nend", unassigned_ocr_reviews=[]))
    group_fragment_evidence(layouts)
    blocks = []
    for page in layouts:
        n = page.page_number
        _isolate_background_lines(page)
        assert len(page.unassigned_ocr_reviews) == (n <= 3)
        assert len(page.ocr_lines) == (2 if n <= 3 else 3)
        if n <= 3:
            assert page.text_without_tables.split() == ["A", "end"]
        blocks.append(Block(str(n), "d", BlockType.PARAGRAPH, page.text_without_tables, dict(
            page=n, lines=page.ocr_lines, unassigned_ocr_reviews=page.unassigned_ocr_reviews)))
    items = recognition_items(blocks)
    assert len(items) == 7
    assert [i["page"] for i in items if i.get("background_excluded")] == [1, 2, 3]
    assert "_background_angle" not in repr(blocks)

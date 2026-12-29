"""A blank is not a zero. Recovered digits must be anchored in both crops."""

from unittest.mock import Mock

import pytest

from parsecore.ocr_cell_context import recover_numeric_cells

Image = pytest.importorskip("PIL.Image")
ImageDraw = pytest.importorskip("PIL.ImageDraw")
pytest.importorskip("numpy")


def recover(*, initial="", ink=True, left="8", right="8", upright="8", threshold=0.5):
    image = Image.new("RGB", (300, 180), "white")
    draw = ImageDraw.Draw(image)
    lines = []
    for row, value in enumerate(["7", initial, "20"]):
        for col, text in enumerate(["Group", value, "Check"]):
            x, y = col * 100 + 32, row * 60 + 20
            box = (x, y, x + 20, y + 20)
            if text or ink:
                draw.rectangle(box, fill="black")
            if text:
                lines.append(
                    dict(line_id=f"l{row}-{col}", text=text, bbox=box, confidence=0.6)
                )
    grid = ([0, 100, 200, 300], [0, 60, 120, 180])
    results = []
    for a, b in [("7", "7"), (left, right), ("20", "20")]:
        results.extend([(f"Group {a}", 0.91), (f"{b} Check", 0.89)])
    recognize = Mock(side_effect=[(results, 0), ([(upright, 0.85)], 0)])
    recover_numeric_cells(image, grid, grid, lines, recognize, threshold)
    return [r for r in lines if r["line_id"] in ("l1-1", "ocr-cell-1-1")]


def test_recovered_zero_has_its_own_source_box():
    (cell,) = recover(left="0", right="0")
    assert cell["text"] == "0"
    assert cell["bbox"] == (132, 80, 153, 101)


def test_blank_or_conflicting_or_weak_readings_stay_empty():
    assert recover(ink=False) == []
    assert recover(right="0") == []
    assert recover(threshold=0.95) == []


def test_reread_preserves_original_and_needs_upright_confirmation():
    (cell,) = recover(initial="6", left="9", right="9", upright="9")
    assert (cell["text"], cell["initial_text"]) == ("9", "6")
    (cell,) = recover(initial="6", left="9", right="9", upright="6")
    assert cell["text"] == "6"
    assert cell["context_candidate"] == "9"


@pytest.mark.parametrize(
    "meta",
    [
        {"ocr_unresolved_cells": [{"row_index": 1, "col_index": 2}]},
        {"lines": [{"context_candidate": "9", "text": "6"}]},
        {"lines": [{"context_candidate": "9", "initial_text": "6", "text": "9"}]},
    ],
)
def test_missing_or_conflicting_values_cannot_be_automatically_published(meta):
    from parsecore.models import Block, BlockType
    from parsecore.validation import validate_run

    block = Block("test", "sample", BlockType.TABLE, "Label Count", {"page": 1, **meta})
    report = validate_run(blocks=[block], required_artifacts=())
    assert "uncertain_ocr_tables" in report.reviews
    assert report.status.value == "needs_review"

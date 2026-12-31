from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from parsecore.pdf_cell_recovery import inspect_cell, verify_visual_blanks


def test_isolated_vertical_mark_is_not_a_blank():
    image = Image.new("RGB", (400, 100), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((375, 0, 380, 99), fill="black")
    item = inspect_cell(image, None, 0)
    assert item["status"] == "possible_grid_rule"
    table = SimpleNamespace(visual_blanks=[], unresolved_cells=[item])
    verify_visual_blanks(None, None, table)
    assert table.unresolved_cells and not table.visual_blanks
    draw.point((150, 50), fill=(254, 254, 254))
    assert inspect_cell(image, None, 0)["status"] == "ink_present"


@pytest.mark.parametrize("variant", ("rule", "short", "dot", "glyph", "displaced"))
def test_cross_row_rule_requires_vector_and_two_matching_renderings(variant):
    pdf = pytest.importorskip("pymupdf")
    with pdf.open() as doc:
        p = doc.new_page(width=120, height=120)
        box = (10, 50, 90, 70)
        y0, y1 = (50, 70) if variant == "short" else (20, 100)
        p.draw_rect((85, y0, 86, y1), color=None, fill=(0, 0, 0))
        if variant == "dot":
            p.draw_circle((45, 60), 0.25, color=None, fill=(0, 0, 0))
        if variant == "glyph":
            p.insert_text((32, 62), "1", fontsize=8)
        image = Image.new("RGB", (400, 100), "white")
        left = 360 if variant == "displaced" else 375
        ImageDraw.Draw(image).rectangle((left, 0, left + 4, 99), fill="black")
        item = dict(inspect_cell(image, None, 0), bbox=box)
        table = SimpleNamespace(visual_blanks=[], unresolved_cells=[item])
        verify_visual_blanks(doc, SimpleNamespace(page_number=1, width=120, height=120), table)
        assert bool(table.visual_blanks) == (variant == "rule")
        assert bool(table.unresolved_cells) == (variant != "rule")
        if table.visual_blanks:
            assert table.visual_blanks[0]["blank_basis"] == "cross_row_vector_rule"

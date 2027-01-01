"""Oblique lines are hints for review. Never infer their content or purpose."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from parsecore.pdf_background_review import background_evidence

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")
Image = pytest.importorskip("PIL.Image")

_BOX = (250, 250, 350, 350)
_READS = [("ABCD1234EFGH", 0.92)] * 2 + [("OTHER5678LINE", 0.93)] * 2


def _scene(angle=45, rows=(274, 322), color=206):
    frame = np.full((600, 600), 255, np.uint8)
    for y in rows:
        cv2.putText(frame, "ABCDEFGH12345678", (112, y),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.2, color, 2, cv2.LINE_AA)
    rotated = cv2.warpAffine(
        frame, cv2.getRotationMatrix2D((300, 300), angle, 1), (600, 600), borderValue=255,
    )
    return Image.fromarray(rotated).convert("RGB")


def _page():
    return SimpleNamespace(width=600, height=600, chars=[], lines=[], rects=[], curves=[], annots=[], pdf=SimpleNamespace())


@pytest.mark.parametrize("angle", [-45, 45])
def test_angle_requires_two_full_lines_and_document_local_context(angle):
    page = _page()
    raster = _scene(angle)
    recognize = Mock(return_value=(_READS, 0))
    assert background_evidence(page, raster, _BOX, recognize, 0.5) == angle
    assert len(recognize.call_args.args[0]) == 4
    assert background_evidence(page, raster, _BOX, recognize, 0.5) == angle
    recognize.assert_called_once()
    page.chars.append(dict(x0=255, x1=270, top=260, bottom=290))
    assert background_evidence(page, raster, _BOX, recognize, 0.5) is None
    page.chars.clear()
    page.lines.append(dict(x0=250, x1=280, top=270, bottom=270))
    assert background_evidence(page, raster, _BOX, recognize, 0.5) is None
    page.lines.clear()
    raster.putpixel((360, 300), (0, 0, 0))  # Outside detector, within checked context.
    assert background_evidence(page, raster, _BOX, recognize, 0.5) is None
    recognize.assert_called_once()
    assert background_evidence(_page(), _scene(angle), _BOX, recognize, 0.5) == angle
    assert recognize.call_count == 2


@pytest.mark.parametrize("scene", [
    dict(angle=0), dict(angle=90), dict(angle=10), dict(rows=()),
    dict(rows=(322,)), dict(color=90),
])
def test_horizontal_labels_single_diagonal_and_strong_ink_do_not_qualify(scene):
    recognize = Mock(return_value=(_READS, 0))
    assert background_evidence(_page(), _scene(**scene), _BOX, recognize, 0.5) is None
    recognize.assert_not_called()


@pytest.mark.parametrize("color", [(245, 245, 245), (253, 254, 255), (0, 0, 0)])
def test_extra_ink_across_two_bands_stays_in_body_review(color):
    raster = _scene()
    raster.paste(color, (256, 285, 343, 289))
    assert background_evidence(_page(), raster, _BOX, Mock(return_value=(_READS, 0)), 0.5) is None


@pytest.mark.parametrize("readings", [
    [("", 0.0)] * 4,
    [("short", 0.99)] * 4,
    _READS[:-1],
    [("ABCD1234EFGH", 0.84), *_READS[1:]],
    [("ABCD1234EFGH", float("nan")), *_READS[1:]],
    [("DIFFERENT123", 0.99), *_READS[1:]],
])
def test_unusable_or_disagreeing_rotation_never_qualifies(readings):
    recognize = Mock(return_value=(readings, 0))
    assert background_evidence(_page(), _scene(), _BOX, recognize, 0.5) is None
    recognize.assert_called_once()


def test_stricter_user_threshold_errors_and_offpage_context():
    recognize = Mock(return_value=(_READS, 0))
    assert background_evidence(_page(), _scene(), _BOX, recognize, 0.95) is None
    assert background_evidence(_page(), _scene(), (0, 0, 100, 100), recognize, 0.5) is None
    recognize.assert_called_once()
    recognize.side_effect = ValueError("no recognition")
    assert background_evidence(_page(), _scene(), _BOX, recognize, 0.5) is None
    assert recognize.call_count == 2


@pytest.mark.parametrize(("readings", "expected"), [
    (("A", "A", "A"), 0),
    (("A", "B"), 0),
    (("A", "B", "A"), 3),
])
def test_oblique_support_still_requires_cross_page_disagreement(readings, expected):
    from parsecore.pdf_ocr_conflicts import group_fragment_evidence, mark_body_conflicts

    page = _page()
    page.images = [dict(x0=0, top=0, x1=600, bottom=600)]
    page.to_image = Mock(return_value=SimpleNamespace(original=_scene()))

    def recognize(crops):
        return (_READS if len(crops) == 4 else [("", 0.0)] * 2), 0

    layouts = []
    for number, text in enumerate(readings, 1):
        line = dict(text=text, bbox=_BOX, source_kind="pdf_ocr_fallback", confidence=0.6)
        mark_body_conflicts(page, [line], recognize, 0.5)
        layouts.append(SimpleNamespace(page_number=number, ocr_lines=[line]))
    group_fragment_evidence(layouts)
    lines = [layout.ocr_lines[0] for layout in layouts]
    assert sum(bool(line.get("fragment_disagreement")) for line in lines) == expected
    assert all(line.get("review_reason") == "ocr_unconfirmed_fragment" for line in lines)
    assert all(line["bbox"] == _BOX and "_background_angle" not in line for line in lines)
    assert tuple(line["text"] for line in lines) == readings

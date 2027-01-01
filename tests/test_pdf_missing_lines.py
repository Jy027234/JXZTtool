from types import SimpleNamespace

import pytest

from parsecore.pdf_missing_lines import find_missing_lines

Image = pytest.importorskip("PIL.Image")
ImageDraw = pytest.importorskip("PIL.ImageDraw")
pytest.importorskip("numpy")


def _fixture():
    image = Image.new("RGB", (640, 200), "white")
    draw = ImageDraw.Draw(image)
    for x in range(76, 530, 9):
        draw.rectangle((x, 75, x + 3, 84), "black")
    page = SimpleNamespace(
        width=320, height=100,
        to_image=lambda resolution: SimpleNamespace(original=image.resize((960, 300))),
    )
    return page, image, [{"bbox": (30, 20, 260, 30)}, {"bbox": (40, 47, 110, 57)}]


def test_line_gap_keeps_review_even_when_independent_renders_agree():
    page, image, lines = _fixture()
    sizes = []
    text = "Example synthetic missing line"

    def recognize(crops):
        sizes.append(crops[0].shape)
        return [(text, 0.98 if len(sizes) == 1 else 0.95)], 0

    [issue] = find_missing_lines(page, image, lines, recognize, 0.5)
    assert len(set(sizes)) == 2
    assert issue["reason"] == "unrecovered_text"
    assert issue["region_reason"] == "missed_ocr_line"
    assert issue["candidate"] == text
    assert issue["confidence"] == 0.95
    assert 30 <= issue["bbox"][1] < issue["bbox"][3] <= 47
    assert len(lines) == 2 and all("text" not in row for row in lines)


@pytest.mark.parametrize("failure", ["conflict", "low_score", "provider_error", "same_render"])
def test_uncertain_gap_has_no_text_or_score(failure):
    page, image, lines = _fixture()
    if failure == "same_render":
        page.to_image = lambda resolution: SimpleNamespace(original=image)
    answers = iter(["Example synthetic line", "Example synthetic lines"])

    def recognize(crops):
        if failure == "provider_error":
            raise RuntimeError("synthetic error")
        return [(next(answers), 0.91 if failure == "low_score" else 0.98)], 0

    [issue] = find_missing_lines(page, image, lines, recognize, 0.93)
    assert set(issue) == {"reason", "region_reason", "bbox"}


@pytest.mark.parametrize("kind", ["blank", "rule", "covered", "different_column", "normal_spacing"])
def test_skip_nontext_or_existing_evidence(kind):
    page, image, lines = _fixture()
    if kind in ("blank", "rule"):
        image.paste("white", (0, 0, 640, 200))
        if kind == "rule":
            ImageDraw.Draw(image).rectangle((75, 75, 530, 84), "black")
    elif kind == "covered":
        lines.append({"bbox": (36, 36, 272, 44)})
    elif kind == "different_column":
        lines[1]["bbox"] = (110, 47, 180, 57)
    else:
        lines[1]["bbox"] = (40, 34, 110, 44)
    assert not find_missing_lines(page, image, lines, lambda _: pytest.fail("costly retry"), 0.5)


def test_low_resolution_requires_two_new_renders_only_for_visible_gap():
    page, image, lines = _fixture()
    calls = []

    def render(resolution):
        calls.append(resolution)
        return SimpleNamespace(original=image if resolution == 144 else image.resize((960, 300)))

    page.to_image = render
    low = image.resize((480, 150), Image.Resampling.NEAREST)

    def recognize(crops):
        return [("Synthetic text for offline checking", 0.96)], 0

    assert not find_missing_lines(
        page, low, lines, recognize, 0.5, table_bboxes=[(30, 31, 275, 45)]
    )
    assert not calls
    [issue] = find_missing_lines(page, low, lines, recognize, 0.5)
    assert calls == [144, 216]
    assert issue["confidence"] == 0.96


def test_failed_second_render_preserves_missing_line_warning():
    page, image, lines = _fixture()

    def render(resolution):
        raise RuntimeError("synthetic failure")

    page.to_image = render
    [issue] = find_missing_lines(
        page, image, lines, lambda crops: ([("Synthetic text for offline checking", 0.99)], 0), 0.5
    )
    assert "candidate" not in issue
    assert issue["region_reason"] == "missed_ocr_line"

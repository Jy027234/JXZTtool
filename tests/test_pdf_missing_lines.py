from types import SimpleNamespace

import pytest

from parsecore import pdf_missing_lines
from parsecore.ocr import RapidOcrEngineAdapter
from parsecore.pdf_missing_lines import find_missing_lines, recover_missing_lines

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


def _missing(text="Synthetic prose missing from this document"):
    page, image, lines = _fixture()
    page.page_number = 1
    engine = RapidOcrEngineAdapter(SimpleNamespace(text_recognizer=lambda _: ([(text, .98)], 0)))
    missed = find_missing_lines(page, image, lines, engine.text_recognizer, .5)
    src = SimpleNamespace(rotation=0, first_widget=None, first_annot=None,
                          rect=page, get_image_info=lambda: [])
    return page, missed, lines, engine, [src]


def test_exact_cross_render_and_context_recover_once(monkeypatch):
    page, missed, lines, engine, document = _missing()
    original = dict(missed[0])
    text, box = original["candidate"], original["bbox"]
    missed.append({"bbox": (0, 0, 10, 10), "region_reason": "missed_ocr_line"})
    monkeypatch.setattr(pdf_missing_lines, "_cross_read",
                        lambda *_: ((text, .92), (text, .91), box))
    evidence, rows = recover_missing_lines(page, missed, lines, engine, .5, document=document)
    assert len(rows) == len(evidence) == len(missed) == 1
    assert missed[0]["bbox"] == (0, 0, 10, 10)
    assert rows[0]["region_retry"] and rows[0]["text"] == text
    assert rows[0]["bbox"] == evidence[0]["bbox"] == evidence[0]["context_bbox"] == box
    assert rows[0]["confidence"] == evidence[0]["confidence"] == .91
    assert evidence[0]["candidate_dpi"] == [144, 216]
    assert evidence[0]["verification_method"] == "mupdf_crop_and_context_exact"
    assert evidence[0]["reason"] == "recovered_text"
    retry = [original]
    assert recover_missing_lines(page, retry, lines + rows, engine, .5, document=document) == ([], [])
    assert retry == [original]


@pytest.mark.parametrize("case", [
    "no_document", "wrong_page_size", "annotation", "rotation", "table", "existing", "duplicate",
    "missing_render", "one_scale", "numeric", "image", "context_disagrees", "crop_disagrees",
    "spacing", "shifted", "low_context", "no_context", "no_crop", "provider_error", "remote",
])
def test_unsafe_gaps_keep_source_and_review(monkeypatch, case):
    text = "Synthetic technical text for verification" + (" 123" if case == "numeric" else "")
    page, missed, lines, engine, document = _missing(text)
    issue = missed[0]
    box = issue["bbox"]
    if case == "no_document":
        document = None
    elif case == "wrong_page_size":
        document[0].rect = SimpleNamespace(width=500, height=400)
    elif case == "annotation":
        document[0].first_annot = object()
    elif case == "rotation":
        document[0].rotation = 90
    elif case == "existing":
        lines.append({"bbox": box})
    elif case == "duplicate":
        lines[0]["text"] = text
    elif case == "missing_render":
        issue.pop("candidate_dpi")
    elif case == "one_scale":
        issue["candidate_dpi"] = [144, 144]
    elif case == "image":
        document[0].get_image_info = lambda: [{"bbox": box}]
    elif case == "remote":
        engine = lambda *_: pytest.fail("remote invocation")

    def check(*args):
        if case == "provider_error":
            raise RuntimeError("synthetic failure")
        if case == "remote":
            pytest.fail("remote invocation")
        tight = None if case == "no_crop" else (text + ("s" if case == "crop_disagrees" else ""), .97)
        context = text.replace(" ", "  ") if case == "spacing" else text
        if case == "context_disagrees":
            context += "s"
        if case == "shifted":
            return tight, (context, .96), (box[0] + 20, *box[1:])
        if case == "no_context":
            return tight, None, None
        return tight, (context, .71 if case == "low_context" else .95), box

    monkeypatch.setattr(pdf_missing_lines, "_cross_read", check)
    assert recover_missing_lines(
        page, missed, lines, engine, .5, document=document, table_bboxes=[box] if case == "table" else [],
    ) == ([], [])
    assert missed == [issue] and issue["candidate"] == text and issue["bbox"] == box
    if case == "numeric":
        assert issue["line_detail"] == "numeric_unverified"
        assert issue["numeric_candidate"] and issue["context_located"]
        assert issue["crop_agreement"] == issue["context_agreement"] == "exact"
    if case == "spacing":
        assert issue["context_agreement"] == "spacing_only"
    if case == "shifted":
        assert issue["context_located"] and not issue["context_aligned"]


@pytest.mark.parametrize("case", ["unique", "split", "weak", "shifted"])
def test_context_relocates_exactly_one_line_at_original_position(case):
    pdf = pytest.importorskip("pymupdf")
    text = "Synthetic text from a separate context"
    box = (80, 60, 210, 75)

    class Detector:
        def text_recognizer(self, crops):
            return [(text, .98)], 0

        def __call__(self, pixels):
            x = 100 if case != "shifted" else 300
            polygon = [[x, 200], [533, 200], [533, 250], [x, 250]]
            return [[polygon, text, .7 if case == "weak" else .95]] * (2 if case == "split" else 1), {}

    with pdf.open() as doc:
        page = doc.new_page(width=360, height=180)
        page.insert_text((83, 71), text, fontsize=7)
        tight, context, found = pdf_missing_lines._cross_read(page, box, Detector(), .85)
    assert tight == (text, .98)
    assert bool(context) == (case in ("weak", "unique"))
    assert bool(found) == (case in ("weak", "unique"))


@pytest.mark.parametrize("case", [
    "new", "original", "missing_detector", "weak", "shifted", "context_conflict", "numeric",
    "crop_conflict", "original_conflict", "unavailable", "changed_character", "spacing",
    "clipped_spacing", "second_scale_conflict", "adjacent", "table", "image", "prose_duplicate",
])
def test_independent_detector_and_isolated_crops_cannot_vote_away_a_conflict(monkeypatch, case):
    import numpy as np

    text = "Synthetic source line for review" + (" 123" if case == "numeric" else "")
    page, missed, lines, engine, document = _missing(text)
    issue = missed[0]
    box = issue["bbox"]
    if case not in ("original", "original_conflict"):
        for key in ("candidate", "candidate_dpi", "confidence"):
            issue.pop(key)
    expanded = (box[0], box[1]-1, box[2], box[3]+1)
    if case == "adjacent":
        lines[0]["bbox"] = (30, 20, 260, box[1]-.25)
    if case == "image":
        document[0].get_image_info = lambda: [{"bbox": expanded}]
    if case == "prose_duplicate":
        lines[0]["text"] = text

    class Reader:
        def recognize(self, images):
            if case == "unavailable":
                return []
            conflict = case in ("crop_conflict", "original_conflict") or (
                case == "second_scale_conflict" and images[0].shape[0] == 32
            )
            return [(text + ("s" if conflict else ""), .96)]

    def context(source, rect, detect):
        if case == "missing_detector":
            return None, None
        located = (box[0]+30, *box[1:]) if case == "shifted" else box
        return (text + ("s" if case == "context_conflict" else ""), .72 if case == "weak" else .92), located

    def isolated(source, rect, dpi=180):
        pixels = np.zeros((24 if dpi == 180 else 32, 320, 3), dtype=np.uint8)
        return pixels, box if case == "spacing" else expanded

    raw = text
    if case in ("clipped_spacing", "spacing", "second_scale_conflict"):
        raw = text.replace(" ", "")
    if case == "changed_character":
        raw += "s"
    monkeypatch.setattr(pdf_missing_lines, "_isolated_gap", isolated)
    monkeypatch.setattr(pdf_missing_lines, "_context_read", context)
    monkeypatch.setattr(pdf_missing_lines, "_cross_read", lambda *_: ((raw, .97), (text, .99), box))
    evidence, rows = recover_missing_lines(
        page, missed, lines, engine, .5, document=document, secondary=Reader(),
        table_bboxes=[(30, box[3]+.25, 260, 50)] if case == "table" else [],
    )
    if case in ("new", "original", "clipped_spacing"):
        assert not missed and len(rows) == len(evidence) == 1
        assert rows[0]["text"] == text and rows[0]["confidence"] == .92
        assert rows[0]["bbox"] == evidence[0]["bbox"] == expanded
        assert evidence[0]["verification_method"] == "dual_ocr_gap_and_context_exact"
        assert evidence[0]["secondary_bbox"] == box
        assert bool(evidence[0].get("crop_clipped")) == (case == "clipped_spacing")
    else:
        assert not rows and not evidence and missed == [issue]
        assert issue["candidate"] == text and issue.get("line_detail")
        if case in ("adjacent", "table"):
            assert issue["line_detail"] == "clipped_row"
        if case == "numeric":
            assert issue["line_detail"] == "numeric_unverified"
        if case in ("spacing", "changed_character", "second_scale_conflict"):
            assert issue["line_detail"] == "crop_conflict"


@pytest.mark.parametrize("case", ["isolated", "side", "second_row", "merged"])
def test_gap_rescan_includes_cut_ink_but_never_crosses_a_row(case):
    pdf = pytest.importorskip("pymupdf")
    with pdf.open() as doc:
        page = doc.new_page(width=360, height=180)
        box = (80, 60, 210, 72)
        page.draw_rect((82, 59, 208, 73), color=None, fill=(0, 0, 0))
        if case == "side":
            page.draw_rect((75, 61, 77, 66), color=None, fill=(0, 0, 0))
        elif case == "second_row":
            page.draw_rect((81, 68, 209, 70), color=None, fill=(1, 1, 1))
        elif case == "merged":
            page.draw_rect((82, 72, 208, 80), color=None, fill=(0, 0, 0))
        result = pdf_missing_lines._isolated_gap(page, box)
        if case != "isolated":
            assert result is None
        else:
            pixels, expanded = result
            assert expanded[1] < box[1] and expanded[3] > box[3]
            assert pixels[[0, -1]].min() >= 160


@pytest.mark.parametrize("case", ["complete", "spacing", "character", "other_column", "adjacent", "low"])
def test_horizontal_extension_keeps_review_and_requires_two_models_at_two_scales(case):
    pdf = pytest.importorskip("pymupdf")
    text = "Synthetic technical row with a clipped ending"
    box = (70, 60, 220, 72)
    issue = dict(bbox=box, region_reason="missed_ocr_line")
    pending = [issue]

    class Secondary:
        def recognize(self, crops):
            changed = text.replace(" ", "") if case == "spacing" else text
            return [(text, .97), (changed + ("s" if case == "character" else ""), .70 if case == "low" else .94)]

        def __call__(self, image):
            return []

    def primary(crops):
        return [(text, .96) for _ in crops], 0

    engine = RapidOcrEngineAdapter(SimpleNamespace(text_recognizer=primary))
    page = SimpleNamespace(width=360, height=180, page_number=1)
    lines = [{"bbox": (245, 59, 282, 75)}] if case == "adjacent" else []
    with pdf.open() as doc:
        source = doc.new_page(width=360, height=180)
        for x in range(71, 280, 5):
            if case == "other_column" and 185 <= x < 215:
                continue
            source.draw_rect((x, 61, x+2, 71), color=None, fill=(0, 0, 0))
        assert recover_missing_lines(page, pending, lines, engine, .5, document=doc, secondary=Secondary()) == ([], [])
    assert pending == [issue] and issue["bbox"] == box
    if case in ("low", "other_column", "character"):
        assert "candidate" not in issue
        if case == "character":
            assert issue["line_detail"] == "extended_row_conflict"
    else:
        assert issue["candidate"] == text and issue["line_detail"] == "extended_row"
        assert issue["extended_row_overlap"] == (case == "adjacent")
        assert issue["extended_spacing_only"] == (case == "spacing")
        assert issue["extended_bbox"][2] > box[2]
        assert issue["page_width"] == 360 and issue["page_height"] == 180


@pytest.mark.parametrize("case", ["split", "overlap", "low", "other_row"])
def test_split_context_is_review_only_even_when_reassembled_text_matches(case):
    pdf = pytest.importorskip("pymupdf")
    box = (80, 60, 210, 75)

    def detect(image):
        x = 180 if case == "overlap" else 305
        y = 235 if case == "other_row" else 200
        return [
            ([[x, y], [533, y], [533, 250], [x, 250]], "synthetic row", .7 if case == "low" else .95),
            ([[100, 200], [300, 200], [300, 250], [100, 250]], "Example", .98),
        ]

    with pdf.open() as doc:
        page = doc.new_page(width=360, height=180)
        reading, located = pdf_missing_lines._context_read(page, box, detect)
    assert located is None
    if case == "split":
        assert reading == ("Example synthetic row", .95, "split")
    else:
        assert not reading or len(reading) == 2


def _geometry_page(monkeypatch, *, invisible=False):
    pdf = pytest.importorskip("pymupdf")
    doc = pdf.open()
    page = doc.new_page(width=560, height=200)
    # Keep real glyph geometry and pixels. Simulate a damaged Type3 text mapping.
    for baseline in (80, 96):
        page.insert_text((110, baseline), "Simple printed example with a long missing row of words",
                         fontsize=12, render_mode=3 if invisible else 0)
    monkeypatch.setattr(pdf.Page, "get_fonts", lambda self: [(1, "", "Type3")])
    return doc, SimpleNamespace(page_number=1, width=560, height=200)


def test_trace_recovers_coverage_of_adjacent_missing_rows_and_skips_existing_boxes(monkeypatch):
    from parsecore.pdf_missing_lines import find_unread_rows

    doc, page = _geometry_page(monkeypatch)
    lines = [{"bbox": (30, 62, 42, 81)}, {"bbox": (100, 110, 490, 123)}]
    with doc:
        upper, lower = find_unread_rows(doc, page, lines, [], [])
        assert all(row["region_reason"] == "missed_ocr_line" for row in [upper, lower])
        assert upper["bbox"][3] < lower["bbox"][1]
        assert find_unread_rows(doc, page, lines, [upper], []) == [lower]
        assert not find_unread_rows(doc, page, lines + [upper], [], [lower["bbox"]])
        assert not find_unread_rows(doc, page, lines, [], [(0, 40, 560, 101)])
        assert not find_unread_rows(None, page, lines, [], [])


def test_trace_requires_two_visible_bands_at_the_same_position(monkeypatch):
    from parsecore.pdf_missing_lines import find_unread_rows

    lines = [{"bbox": (30, 15, 400, 22)}]
    with monkeypatch.context() as invisible:
        doc, page = _geometry_page(invisible, invisible=True)
        with doc:
            assert not find_unread_rows(doc, page, lines, [], [])
    doc, page = _geometry_page(monkeypatch)
    with doc:
        monkeypatch.setattr(pdf_missing_lines, "_trace_ink",
                            lambda source, xs, y, h, dpi: (100, y-10, 430 if dpi == 144 else 446, y))
        assert not find_unread_rows(doc, page, lines, [], [])


@pytest.mark.parametrize("case,detail", [
    ("agree", "context_unconfirmed"), ("numeric", "numeric_unverified"),
    ("conflict", "crop_conflict"), ("low", "secondary_unconfirmed"), ("error", None),
])
def test_extra_row_crops_never_resolve_an_alert_by_themselves(monkeypatch, case, detail):
    from parsecore.pdf_missing_lines import find_unread_rows, read_trace_candidate

    doc, page = _geometry_page(monkeypatch)
    text = "A second long line in this example" + (" 201" if case == "numeric" else "")
    def recognize(images):
        assert len(images) == 2 and images[1].shape[1] > images[0].shape[1]
        if case == "error":
            raise ValueError
        return [(text, .98), (text, .99)]

    def primary(images):
        return [(text, .98), (text + ("s" if case == "conflict" else ""), .7 if case == "low" else .98)], 0

    with doc:
        issue = find_unread_rows(doc, page, [{"bbox": (20, 20, 100, 30)}], [], [])[0]
        read_trace_candidate(doc[0], issue, SimpleNamespace(text_recognizer=primary),
                             SimpleNamespace(recognize=recognize), .5)
        assert issue["reason"] == "unrecovered_text"
        assert issue.get("line_detail") == detail
        assert issue.get("candidate") == (text if detail else None)

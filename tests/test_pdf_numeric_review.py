from contextlib import contextmanager
from io import BytesIO
from unittest.mock import Mock

import pytest

from parsecore.pdf_numeric_review import review_numeric_lines

pdf = pytest.importorskip("pymupdf")
pdfplumber = pytest.importorskip("pdfplumber")
pytest.importorskip("numpy")


@contextmanager
def _sample(*, hidden=False, extra="", cover=False):
    with pdf.open() as doc:
        page = doc.new_page(width=250, height=140)
        page.insert_text((20, 40), "B123456789" + extra, render_mode=3 if hidden else 0)
        if cover:
            page.draw_rect((19, 25, 110, 46), fill=(1, 1, 1))
        with pdfplumber.open(BytesIO(doc.tobytes())) as reader:
            yield reader.pages[0], doc


def _line(**kwargs):
    return dict({
        "text": "8123456789", "source_kind": "pdf_ocr_fallback", "confidence": .78,
        "bbox": (18, 27, 84, 45),
    }, **kwargs)


def _conflict(review_candidate="B123456789", **kwargs):
    return _line(review_reason="ocr_numeric_conflict", review_candidate=review_candidate, **kwargs)


def test_exact_opaque_painted_native_line_marks_evidence_without_editing_text():
    with _sample() as (page, doc):
        line = _conflict()
        review_numeric_lines(page, [line], None, .5, document=doc)
        assert line == _conflict(numeric_native_verified=True)


@pytest.mark.parametrize("options", [{"hidden": True}, {"extra": "1"}, {"cover": True}])
def test_conflict_survives_invisible_incomplete_or_occluded_native_text(options):
    with _sample(**options) as (page, doc):
        line = _conflict()
        review_numeric_lines(page, [line], None, .5, document=doc)
        assert line == _conflict()


def test_missing_or_misaligned_evidence_never_clears_a_review():
    with _sample() as (page, doc):
        line = _conflict()
        review_numeric_lines(page, [line], None, .5)
        assert line == _conflict()
        page.chars[0]["matrix"] = (1, 0, 0, 1, 0, 0)
        review_numeric_lines(page, [line], None, .5, document=doc)
        assert line == _conflict()


def test_isolated_substitution_adds_a_review_only_and_is_bounded():
    with _sample() as (page, doc):
        lines = [_line() for _ in range(5)]
        recognize = Mock(return_value=([("8123456789", .97), ("B123456789", .91)], 0))
        review_numeric_lines(page, lines, recognize, .5, document=doc)
        assert recognize.call_count == 4
        assert lines == [_conflict()] * 4 + [_line()]


@pytest.mark.parametrize("readings", [
    [("8123456789", .98), ("08123456789", .96)],
    [("B123456789", .94), ("9123456789", .96)],
    [("B123456789", .82), ("8123456789", .99)],
    [("B123456789", .94), ("8123456789", float("nan"))],
    [("B123456789", .99)],
])
def test_neighbours_ties_and_weak_or_broken_reads_do_not_add_candidates(readings):
    with _sample() as (page, doc):
        line = _line()
        review_numeric_lines(page, [line], lambda _: (readings, 0), .9, document=doc)
        assert line == _line()


def test_preserve_other_reviews_and_skip_table_pages():
    with _sample() as (page, doc):
        recognize = Mock()
        line = _line(review_reason="ocr_text_conflict")
        review_numeric_lines(page, [line, _line(bbox=None), _line(confidence=.98)], recognize, .5,
                             document=doc)
        review_numeric_lines(page, [_line(row_index=0), _line()], recognize, .5, document=doc)
        assert line == _line(review_reason="ocr_text_conflict")
        recognize.assert_not_called()


def test_verified_reconciliation_requires_an_exact_paragraph_mapping():
    from parsecore.parsers import _apply_verified_numbers

    with _sample() as (page, doc):
        line = _conflict()
        review_numeric_lines(page, [line], None, .5, document=doc)
        text = line["text"]
        assert _apply_verified_numbers(text + " extra", [line]) == text + " extra"
        assert line == _conflict(numeric_native_verified=True)
        # The identical first reading belongs to another row, not this glyph box.
        first = _line(bbox=(18, 1, 84, 19))
        result = _apply_verified_numbers(text + "\n" + text, [first, line])
        assert result == text + "\nB123456789"
        assert first["text"] == text
        assert line["text"] == "B123456789" and line["source_kind"] == "pdf_native_text"
        assert line["ocr_original"] == text and line["ocr_original_confidence"] == .78
        assert "review_reason" not in line and "review_candidate" not in line


@contextmanager
def _bands(*, clipped=False):
    """Ten synthetic ink bands at known locations. Only the recognition output is mocked."""
    pytest.importorskip("cv2")
    with pdf.open() as doc:
        page = doc.new_page(width=250, height=140)
        for i in range(10):
            page.draw_rect((20 + i * 6, 27 if clipped else 31, 24 + i * 6, 42),
                           color=None, fill=(0, 0, 0))
        with pdfplumber.open(BytesIO(doc.tobytes())) as reader:
            yield reader.pages[0], doc


@pytest.mark.parametrize("full, local, expected", [
    ("1238456789", "23845", "secondary_original_glyph"),
    ("123B456789", "23B45", "secondary_candidate_glyph"),
    ("1238456789", "23B45", "secondary_context_conflict"),
    ("123B456789", "23845", "secondary_context_conflict"),
])
def test_secondary_locates_disagreement_but_never_settles_it(full, local, expected):
    from parsecore.parsers import _apply_verified_numbers

    line = _conflict(text="123 8456789", review_candidate="123B456789")
    reader = Mock()
    reader.recognize.side_effect = [[(full, .96)] * 3, [(local, .96), ("2345", .96)] * 2]
    with _bands() as (page, doc):
        before = line.copy()
        review_numeric_lines(page, [line], None, .5, document=doc, secondary=reader)
    detail = "glyph_supported"
    if expected == "secondary_context_conflict":
        detail = "original_to_candidate" if full == "1238456789" else "candidate_to_original"
    assert line == dict(before, numeric_character_index=4, numeric_evidence=expected,
                        numeric_detail=detail, review_bbox=[38, 31, 42, 42])
    assert _apply_verified_numbers(before["text"], [line]) == before["text"]
    probes = reader.recognize.call_args.args[0]
    for unmasked, masked in zip(probes[::2], probes[1::2]):
        assert unmasked.shape == masked.shape
        assert (unmasked < masked).any() and (unmasked <= masked).all()


@pytest.mark.parametrize("values", [
    [], [("8123456789", .99)] * 2, [("8123456789", .89)] * 3,
    [("8123456789", .99)] * 2 + [("B123456789", .92)],
    [("8123456789", float("nan"))] * 3, [("", .99)] * 3, [("81234.56789", .99)] * 3,
])
def test_no_majority_or_digit_only_agreement_from_secondary(values):
    reader = Mock()
    reader.recognize.return_value = values
    with _bands() as (page, doc):
        line = _conflict()
        review_numeric_lines(page, [line], None, .5, document=doc, secondary=reader)
    assert line == _conflict(numeric_evidence="secondary_inconclusive", numeric_character_index=0,
                             numeric_detail="line_unconfirmed", review_bbox=[20, 31, 24, 42])
    reader.recognize.assert_called_once()


@pytest.mark.parametrize("clipped", [False, True])
def test_clipping_or_hallucination_after_masking_cannot_confirm_a_glyph(clipped):
    reader = Mock()
    reader.recognize.side_effect = [[("8123456789", .99)] * 3, [("812", .99)] * 4]
    with _bands(clipped=clipped) as (page, doc):
        line = _conflict()
        review_numeric_lines(page, [line], None, .5, document=doc, secondary=reader)
    extra = {"numeric_detail": "glyph_unaligned"} if clipped else {
        "numeric_detail": "mask_unconfirmed", "review_bbox": [20, 31, 24, 42],
    }
    assert line == _conflict(numeric_evidence="secondary_original_line", numeric_character_index=0, **extra)
    assert reader.recognize.call_count == (1 if clipped else 2)


def test_new_disagreement_gets_same_evidence_and_ambiguous_edits_get_no_index():
    reader = Mock()
    reader.recognize.return_value = [("8123456789", .99)] * 3
    primary = Mock(return_value=([("8123456789", .97), ("B123456789", .91)], 0))
    with _bands(clipped=True) as (page, doc):
        new = _line()
        ambiguous = _conflict(review_candidate="123456789", numeric_character_index=1)
        untouched = _line(review_reason="ocr_text_conflict")
        review_numeric_lines(page, [new, ambiguous, untouched], primary, .5,
                             document=doc, secondary=reader)
    assert new == _conflict(numeric_character_index=0, numeric_evidence="secondary_original_line",
                            numeric_detail="glyph_unaligned")
    assert ambiguous == _conflict(review_candidate="123456789", numeric_evidence="secondary_original_line",
                                  numeric_detail="multiple_edits")
    assert untouched == _line(review_reason="ocr_text_conflict")
    assert reader.recognize.call_count == 2


def test_secondary_failure_does_not_undo_existing_review_or_override_native_evidence():
    reader = Mock()
    reader.recognize.side_effect = RuntimeError
    with _sample() as (page, doc):
        real = _conflict()
        review_numeric_lines(page, [real], None, .5, document=doc, secondary=reader)
        reader.recognize.assert_not_called()
        assert real == _conflict(numeric_native_verified=True)
    with _bands() as (page, doc):
        line = _conflict(numeric_evidence="secondary_candidate_glyph")
        review_numeric_lines(page, [line], None, .5, document=doc, secondary=reader)
        assert line == _conflict(numeric_evidence="secondary_inconclusive", numeric_character_index=0,
                             numeric_detail="line_unconfirmed", review_bbox=[20, 31, 24, 42])


def test_secondary_checks_are_bounded_and_ignore_unusable_regions():
    with _bands() as (page, doc):
        reader = Mock()
        reader.recognize.return_value = []
        lines = [_conflict(bbox=(-1, 10, 80, 24))] + [_conflict() for _ in range(9)]
        review_numeric_lines(page, lines, None, .5, document=doc, secondary=reader)
        assert reader.recognize.call_count == 7
        assert lines[0] == _conflict(bbox=(-1, 10, 80, 24))
        assert lines[-1] == _conflict()


def test_local_mismatch_is_distinct_from_an_exact_reversal():
    reader = Mock()
    reader.recognize.side_effect = [[("8123456789", .99)] * 3,
                                    [("B12", .98), ("12", .98), ("812", .99), ("12", .99)]]
    with _bands() as (page, doc):
        line = _conflict(bbox=(18.2, 27.4, 83.8, 44.5))
        review_numeric_lines(page, [line], None, .5, document=doc, secondary=reader)
        assert line["numeric_detail"] == "local_disagreement"
        assert line["review_bbox"] == [20, 31, 24, 42]
        assert line["review_reason"] == "ocr_numeric_conflict"
        review_numeric_lines(page, [line], None, .5, document=doc)
        assert line == _conflict(bbox=(18.2, 27.4, 83.8, 44.5))


def test_displaced_or_threshold_sensitive_bands_do_not_create_a_focus():
    from parsecore.pdf_numeric_review import _focus_box

    def view(a, b):
        return None, None, [a, b]

    anchor = [20, 31, 24, 42]
    stable = view(anchor, anchor)
    assert _focus_box([stable, stable, view(anchor, [21, 31, 24, 42])]) is None
    assert _focus_box([stable, stable, view([28, 31, 32, 42], [28, 31, 32, 42])]) is None

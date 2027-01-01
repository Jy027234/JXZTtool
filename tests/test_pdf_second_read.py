from types import SimpleNamespace

from parsecore import pdf_second_read as second
from parsecore.recognition_review import _review_hints


def test_absent_or_unknown_weights_never_corroborate(tmp_path, monkeypatch):
    package = SimpleNamespace(version="3.9.1", locate_file=lambda _: tmp_path)
    monkeypatch.setattr(second.metadata, "distribution", lambda _: package)
    assert second._local_bundle.__wrapped__() is None
    (tmp_path / second._MODELS["Det"][0]).write_bytes(b"different")
    assert second._local_bundle.__wrapped__() is None
    monkeypatch.setattr(second, "_reader", lambda: "second")
    assert second.second_reader(object()) is None
    path = tmp_path / "ch_PP-OCRv3_rec_infer.onnx"
    path.write_bytes(b"custom")
    engine = SimpleNamespace(text_recognizer=SimpleNamespace(session=SimpleNamespace(
        session=SimpleNamespace(_model_path=str(path)))))
    assert second.second_reader(engine) is None
    monkeypatch.setattr(second, "_known_primary", lambda p: p == path)
    assert second.second_reader(engine) == "second"
    monkeypatch.setattr(second, "_local_bundle", lambda: None)
    assert second.second_read_identity() == "unavailable"
    monkeypatch.setattr(second, "_local_bundle", lambda: {"Rec.model_path": "local"})
    assert second.second_read_identity() != "unavailable"


def test_secondary_unavailable_or_inconsistent_output():
    reader = second._Reader({})
    reader._engine = lambda _: SimpleNamespace(boxes=[[]], txts=["abc"], scores=[])
    assert reader(None) == []
    assert reader.recognize([None]) == []
    reader._engine = lambda _: SimpleNamespace(boxes=[[]], txts=["abc"], scores=[.95])
    assert reader(None) == [([], "abc", .95)]


def test_only_structured_hints_are_returned():
    item = {"code": "ocr_numeric_conflict"}
    _review_hints(item, dict(text="X 0", numeric_character_index=2,
                             context_candidate="X O", numeric_evidence="secondary_context_conflict"))
    assert item == dict(code="ocr_numeric_conflict", numeric_character_index=2,
                        numeric_evidence="secondary_context_conflict")
    gap = dict(code="ocr_unresolved_region", region_reason="missed_ocr_line")
    _review_hints(gap, dict(secondary_crop_agreement="exact", secondary_located=True,
                            secondary_aligned="yes", secondary_agreement="private"))
    assert gap == dict(code="ocr_unresolved_region", region_reason="missed_ocr_line",
                       secondary_crop_agreement="exact", secondary_located=True)


def test_secondary_cell_does_not_replace_primary_or_turn_conflict_into_blank():
    from PIL import Image, ImageDraw

    crop = Image.new("RGB", (100, 80), "white")
    ImageDraw.Draw(crop).rectangle((20, 20, 72, 45), fill="black")
    for value, label in [("Z", "conflict"), ("2", "exact"), ("", "unconfirmed")]:
        reader = SimpleNamespace(recognize=lambda views: [(value, .98)] * len(views))
        item = dict(status="candidate", candidate="2")
        second.corroborate_cell(item, crop, reader, .8)
        assert item["candidate"] == "2" and item["status"] == "candidate"
        assert item["cell_evidence"] == label
        hint = dict(code="ocr_unresolved_cell")
        _review_hints(hint, item)
        assert hint == dict(code="ocr_unresolved_cell", cell_detail="candidate", cell_evidence=label)
    item = dict(status="insufficient_confidence")
    second.corroborate_cell(item, crop, SimpleNamespace(recognize=lambda _: []), .8)
    assert item == dict(status="insufficient_confidence", cell_evidence="unavailable")


def test_untrusted_review_positions_and_labels_are_bounded():
    numeric = dict(code="ocr_numeric_conflict")
    for wrong in ([0, 0, 100, 50], [10, 12, True, 14], [11, 13, float("nan"), 16]):
        _review_hints(numeric, dict(bbox=[10, 10, 90, 20], review_bbox=wrong, numeric_detail="private"))
    assert numeric == dict(code="ocr_numeric_conflict")
    gap = dict(code="ocr_region_failure", region_reason="missed_ocr_line")
    row = dict(bbox=[10, 10, 90, 20], page_width=100, page_height=150)
    for wrong in ([0, 0, 95, 20], [1, 10, 101, 20], [11, 10, 95, 20], [0, 9, 95, 26]):
        _review_hints(gap, dict(row, extended_bbox=wrong))
    assert "extended_bbox" not in gap
    _review_hints(gap, dict(row, extended_bbox=[0, 8, 95, 21], split_context_exact=True, partial_context=True))
    assert gap["extended_bbox"] == [0, 8, 95, 21] and gap["split_context_exact"] and gap["partial_context"]

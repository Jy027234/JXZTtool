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

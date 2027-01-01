"""Exercise the product's reviewed publication route with a real validation report."""

from parsecore.models import Block, BlockType, Chunk
from parsecore.recognition_review import recognition_items
from parsecore.run_store import RunArtifacts
from tests.test_publication_replay import SCOPE, URL, client, create, state


def test_review_locators_do_not_duplicate_page_failures_or_include_candidates():
    meta = {"page": 3, "ocr_error_reason": "failed",
            "ocr_region_failures": [{"bbox": [1, 2, 3, 4], "reason": "unread"}]}
    blocks = [
        Block("a", "d", BlockType.PARAGRAPH, "(cid:1)", meta),
        Block("b", "d", BlockType.TABLE, "body", dict(
            meta, table_index=2, lines=[{"context_candidate": "private", "line_id": "l1"}],
            native_cell_review=[{"status": "needs_review", "reason": "superscript_symbol_conflict",
                                 "row_index": 0, "col_index": 1, "candidate": "private"},
                                {"status": "recovered"}])),
    ]
    items = recognition_items(blocks)
    assert [i["code"] for i in items] == [
        "ocr_failed", "ocr_region_failure", "cid_garble", "superscript_symbol_conflict", "ocr_context_conflict"
    ]
    assert items[3]["row_index"] == 0 and items[3]["col_index"] == 1
    assert "private" not in str(items)


def test_review_is_pinned_itemized_and_audited(client):
    rt = client.app.state.runtime
    old = create(client, "published")
    body = Block("b", "synthetic", BlockType.PARAGRAPH, "body", {
        "page": 2, "lines": [{"line_id": "l1", "review_reason": "ocr_numeric_conflict",
                              "review_candidate": "private", "bbox": [10, 20, 30, 40],
                              "review_bbox": [11, 23, 15, 35], "numeric_detail": "original_to_candidate"}]})
    table = Block("t", "synthetic", BlockType.TABLE, "table", {
        "page": 3, "table_index": 1, "ocr_unresolved_cells": [{"row_index": 0, "col_index": 0}]})
    artifacts = RunArtifacts(
        blocks=(body, table), chunks=(Chunk("c", "synthetic", ("b", "t"), "body table"),),
        views={"pages": [{"page_number": 2, "text": "body"}], "records": [{"record_id": "record"}]},
    )
    result = rt.publish_run(**SCOPE, artifacts=artifacts)
    assert not result["published"] and result["validation_status"] == "needs_review", result
    rid = result["parse_run_id"]
    preview = client.get(URL + "/publication").json()["preview"]
    assert preview["run_id"] == rid and "private" not in str(preview)
    items = preview["review_items"]
    assert len(items) == 2
    assert items[0]["bbox"] == [10, 20, 30, 40]
    assert items[0]["review_bbox"] == [11, 23, 15, 35]
    assert items[0]["numeric_detail"] == "original_to_candidate"
    accepted = [dict(item_id=i["item_id"], decision="accept_as_is", reason="verified") for i in items]
    params = dict(parse_run_id=rid, publication_generation=1, reviewer="test", reason="confirmed")
    route = URL + "/publication/publish"
    assert client.post(route, json=params).status_code == 409
    for bad in ([], accepted[:1], [accepted[0]] * 2,
                [accepted[0], dict(accepted[1], item_id=old + ":2")],
                [accepted[0], dict(accepted[1], reason=" ")],
                [accepted[0], dict(accepted[1], decision="correct")]):
        assert client.post(route, json=dict(params, review_decisions=bad)).status_code == 409
    params["review_decisions"] = accepted
    assert client.post(route, json=dict(params, publication_generation=0)).status_code == 409
    assert client.post(route, json={k: v for k, v in params.items() if k != "publication_generation"}).status_code == 409
    assert state(client)["active_run_id"] == old
    assert client.post(route, json=params).status_code == 200
    assert state(client)["active_run_id"] == rid
    event, = (e for e in rt.run_store.pending_publication_events()
              if e["parse_run_id"] == rid and e["event_type"] == "run_published")
    assert event["payload"]["review"]["review_decisions"] == accepted
    assert event["payload"]["validation_status"] == "needs_review"


def test_page_level_conflicts_survive_paragraph_splitting_and_cross_page_merge():
    from types import SimpleNamespace
    from parsecore.parsers import _retain_unassigned_reviews

    line = {"line_id": "p4:x", "page_number": 4, "text": "candidate", "bbox": [2, 3, 4, 5],
            "review_reason": "ocr_unconfirmed_fragment"}
    evidence = {"bbox": [2, 3, 4, 6], "reason": "verified_line_coverage", "line_bboxes": [line["bbox"]]}
    layout = SimpleNamespace(ocr_lines=[line], ocr_region_evidence=[evidence], ocr_region_failures=[])
    _retain_unassigned_reviews(layout, [[]])
    assert not layout.ocr_region_evidence
    assert layout.unassigned_ocr_reviews == [line]
    meta = dict(page=4, unassigned_ocr_reviews=layout.unassigned_ocr_reviews,
                ocr_region_failures=layout.ocr_region_failures)
    blocks = [Block(k, "d", BlockType.PARAGRAPH, "fragment", meta) for k in ("a", "b")]
    region, fragment = recognition_items(blocks)
    assert region["region_reason"] == "line_not_located"
    assert fragment["code"] == "ocr_unconfirmed_fragment"
    assert "candidate" not in str(fragment)
    joined = Block("j", "d", BlockType.PARAGRAPH, "combined", {"page": 3, "page_end": 4, "lines": [line]})
    assert recognition_items([joined])[0]["page"] == 4


def test_untrusted_region_text_is_never_a_review_reason():
    meta = {"page": 1, "ocr_region_failures": [{"bbox": [1, 2, 3, 4], "region_reason": "image_overlap"},
                                                {"bbox": [2, 3, 4, 5], "region_reason": "private"}]}
    first, other = recognition_items([Block("b", "d", BlockType.PARAGRAPH, "fragment", meta)])
    assert first["region_reason"] == "image_overlap"
    assert "region_reason" not in other


def test_legacy_drift_reports_other_blocks_separately_without_claiming_missing_pages():
    from tools.regression_baseline import _drift_breakdown

    base = {"quality": {"page_count": 3}, "block_counts": {"total": 8, "paragraph": 6, "table": 1}}
    new = {"quality": {"page_count": 2, "source_pdf_page_count": 3, "span_covered_page_count": 3,
                       "content_evidence_page_count": 3, "pages_without_content_evidence": []},
           "block_counts": {"total": 10, "paragraph": 5, "table": 1}}
    result = _drift_breakdown(base, new)
    assert result["block_deltas"] == {"total": 2, "paragraph": -1, "table": 0, "other": 3}
    assert result["start_pages"] == 2 and result["missing_content_pages"] == []
    assert not result["comparable_physical_counts"]


def test_image_focus_is_bounded_and_cannot_disclose_candidates_or_replace_source_box():
    box = [10, 10, 100, 100]
    failure = dict(bbox=box, region_reason="image_overlap", image_detail="image_uncovered_ink",
                   review_bbox=[11, 12, 40, 30], candidate="private")
    def items(**changes):
        return recognition_items([Block("a", "d", BlockType.PARAGRAPH, "test", {
            "page": 2, "ocr_region_failures": [dict(failure, **changes)],
        })])[0]
    item = items()
    assert item["review_bbox"] == failure["review_bbox"] and item["bbox"] == box
    assert item["image_detail"] == "image_uncovered_ink" and "private" not in str(item)
    assert "review_bbox" not in items(review_bbox=[1, 2, 200, 300])
    assert "image_detail" not in items(image_detail="private")
    assert "review_bbox" not in items(region_reason="missed_ocr_line")

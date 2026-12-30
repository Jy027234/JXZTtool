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
                              "review_candidate": "private", "bbox": [10, 20, 30, 40]}]})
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

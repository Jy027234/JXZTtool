import json

from tools.gold_encoding import encoding_issues
from tools.provider_gold_evaluation import score_page
from tools.provider_gold_review_status import validate_review_queue


def test_matching_corrupt_labels_cannot_authorize_promotion(tmp_path):
    token = "synthetic (cid:910)"
    expected = {"anchors": [token], "criticalTokens": [token], "tableAnchors": ["abc\ufffd"],
                "blockKinds": ["table"], "orderedAnchors": [], "mustNotBeHeading": []}
    page = dict(id="p", page_number=1, document_id="d", expected=expected, review_status="approved",
                review=dict(reviewer="test", reviewed_at="2027-01-01", source_screenshot="a", notes="done"))
    provider = dict(provider_id="local", status="done", gold_evidence=[
        dict(provider_id="local", source_kind="local", kind="table", text=token + " abc\ufffd",
             position=1, page_number=1)])
    result = score_page(page=page, provider=provider, baseline_elapsed_s=1, approved_provider_ids={"local"})
    assert result["status"] == "blocked" and "undecoded_anchor" in result["vetoes"]
    path = tmp_path / "labels.json"
    original = json.dumps({"pages": [page]})
    path.write_text(original, encoding="utf8")
    status = validate_review_queue(queue_path=path, minimum_approved_pages=1)
    assert status["status"] == "invalid"
    assert len(status["errors"]) == 3
    assert token not in str(status)
    assert path.read_text(encoding="utf8") == original
    assert not list(encoding_issues({"anchors": ["CID references", "设备 A 120"]}))


def test_draft_corrects_all_exact_occurrences_and_revokes_approval():
    import pytest

    from tools.gold_encoding import draft_encoding_revision

    old = "(cid:12)"
    page = dict(id="p", review_status="approved", review={"reviewer": "prior"},
                expected={"anchors": ["keep", old], "orderedAnchors": [old], "tableAnchors": ["\ufffd"]})
    refs = [{"field": "anchors", "index": 2}, {"field": "orderedAnchors", "index": 1}]
    change = dict(page_id="p", original_anchor=old, proposal="verified", refs=refs)
    draft = draft_encoding_revision(page, [change])
    assert draft["review_status"] == "pending" and draft["review"] == {}
    assert draft["expected"]["anchors"] == ["keep", "verified"]
    assert draft["expected"]["orderedAnchors"] == ["verified"]
    assert draft["encoding_revision"] == dict(revised=refs, unresolved=[dict(field="tableAnchors", index=1)])
    assert draft_encoding_revision(page, [])["review_status"] == "pending"
    for bad in [dict(page_id="q"), dict(original_anchor="(cid:13)"), dict(refs=refs[:1]),
                dict(refs=refs * 2), dict(proposal="keep"), dict(proposal=" "),
                dict(proposal="\ufffd"), dict(proposal="A\ue000")]:
        with pytest.raises(ValueError):
            draft_encoding_revision(page, [change | bad])
    with pytest.raises(ValueError):
        draft_encoding_revision(page, [change, change])
    with pytest.raises(ValueError):
        draft_encoding_revision(draft, [change])
    assert page["review"] and page["expected"]["anchors"][1] == old


def test_generated_page_descriptions_cannot_be_body_or_critical_anchors(tmp_path):
    from tools.gold_encoding import anchor_issues

    generic = "第 17 页图示区域"
    expected = {"anchors": [generic], "orderedAnchors": ["第17页图示区域"], "criticalTokens": [generic],
                "blockKinds": ["image"], "tableAnchors": [], "mustNotBeHeading": [generic]}
    assert len(list(anchor_issues(expected))) == 3
    assert not list(anchor_issues({"anchors": ["请核对第 17 页图示区域", "Figure 12"]}))
    page = dict(id="p", page_number=1, document_id="d", expected=expected, review_status="approved",
                review=dict(reviewer="test", reviewed_at="2027-01-01", source_screenshot="a", notes="done"))
    provider = dict(provider_id="local", status="done", gold_evidence=[
        dict(provider_id="local", source_kind="local", kind="image", text=generic, position=1, page_number=1)])
    result = score_page(page=page, provider=provider, baseline_elapsed_s=1, approved_provider_ids={"local"})
    assert result["status"] == "blocked" and result["vetoes"] == ["generated_figure_anchor"]
    path = tmp_path / "labels.json"
    path.write_text(json.dumps({"pages": [page]}), encoding="utf8")
    status = validate_review_queue(queue_path=path, minimum_approved_pages=1)
    assert status["status"] == "invalid" and len(status["errors"]) == 3
    assert generic not in str(status)

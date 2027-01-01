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

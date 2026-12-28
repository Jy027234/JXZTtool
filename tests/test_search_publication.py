"""Formal search must use one run for membership, text and response identity."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from parsecore.asgi import create_app
from parsecore.models import ParseRequest
from parsecore.publication import ValidationStatus
from parsecore.run_store import PublicationPolicyError
from parsecore.validation import ValidationReport
from tests.support import TemporaryWorkspace
from tests.test_run_publication_runtime import CONFIG


class SearchPublicationTests(unittest.TestCase):
    def setUp(self):
        config = CONFIG.replace("local://./var/uploads", "local://__OBJECT_STORE__").replace(
            "[runtime]", '[runtime]\nlog_path = "__OBJECT_STORE__/events.jsonl"'
        )
        self.workspace = self.enterContext(TemporaryWorkspace(config))
        app = create_app(self.workspace.config_path)
        self.client = self.enterContext(TestClient(app))
        self.runtime = app.state.runtime

    def _submit(self, marker, *, large=True):
        path = self.workspace.create_docx(
            f"{marker}.docx",
            [f"{marker} maintenance manual", f"Step 3 Remove the {marker} inspection cover. " * 5],
        )
        return self.runtime.submit(
            ParseRequest(
                doc_id="manual",
                file_path=str(path),
                media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                options={"index": {"embedding_tiers": ["small", "large"] if large else ["small"]}},
            )
        )

    def _search(self, endpoint="search", **params):
        response = self.client.get(
            f"/v1/parse/documents/manual/{endpoint}", params={"q": "inspection cover", **params}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_pending_index_is_unavailable_when_published_run_has_no_large_tier(self):
        self._submit("EARLIER", large=False)
        pending = ValidationReport(status=ValidationStatus.NEEDS_REVIEW, reason="signature")
        with patch("parsecore.runtime.validate_run", return_value=pending):
            self._submit("UNRELEASED")
        state = self.runtime.publication_state(doc_id="manual")
        self.assertTrue(state["preview_run_id"])
        events = [json.loads(line) for line in self.runtime.event_logger.path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(
            [row["parse_run_id"] for row in events if row["event"] == "run_published_for_job"],
            [state["active_run_id"]],
        )
        self.assertEqual(
            [row["parse_run_id"] for row in events if row["event"] == "run_not_published_pending_review"],
            [state["preview_run_id"]],
        )
        self.assertTrue(self.runtime.index.get_layer_chunks(doc_id="manual", layer="high_precision"))
        result = self._search(q="UNRELEASED", index_layer="high_precision")
        self.assertEqual(result["items"], [])
        self.assertFalse(result["index_layer_available"])
        self.assertEqual(result["retrieval_mode"], "index-layer-unavailable")
        self.assertEqual(result["publication"]["served_run_id"], state["active_run_id"])

    def test_published_layer_survives_warning_and_failed_attempts(self):
        self._submit("EARLIER")
        active = self.runtime.publication_state(doc_id="manual")["active_run_id"]
        for status in (ValidationStatus.WARNING, ValidationStatus.REJECTED):
            with self.subTest(status=status):
                report = ValidationReport(status=status, reason="validation")
                with patch("parsecore.runtime.validate_run", return_value=report):
                    if status == ValidationStatus.REJECTED:
                        with self.assertRaises(PublicationPolicyError):
                            self._submit("REJECTED")
                    else:
                        self._submit("PENDING")
                hits, _ = self.runtime.search_document_with_mode(
                    doc_id="manual", query="inspection", index_layer="high_precision"
                )
                self.assertTrue(hits)
                self.assertTrue(all("EARLIER" in hit.text for hit in hits))
                for endpoint, params in (
                    ("search", {}),
                    ("search", {"index_layer": "high_precision"}),
                    ("structure-search", {}),
                    ("tasks/search", {}),
                ):
                    result = self._search(endpoint, **params)
                    self.assertEqual(result["publication"]["served_run_id"], active)
                    self.assertTrue(result["items"], result)
                    self.assertTrue(all("EARLIER" in hit["text"] for hit in result["items"]))

    def test_first_preview_is_not_searchable(self):
        report = ValidationReport(status=ValidationStatus.NEEDS_REVIEW, reason="signature")
        with patch("parsecore.runtime.validate_run", return_value=report):
            self._submit("PREVIEW")
        result = self._search(index_layer="high_precision")
        self.assertFalse(result["index_layer_available"])
        self.assertIsNone(result["publication"]["served_run_id"])
        self.assertEqual(result["items"], [])

    def test_unverified_membership_never_falls_back_to_the_live_index(self):
        self._submit("PUBLISHED")
        snapshot = self.runtime.get_document(doc_id="manual")
        layer = next(row for row in snapshot["index_manifest"]["layers"] if row["name"] == "high_precision")
        self.assertTrue(layer["chunk_ids"])
        layer["chunk_ids"][-1] = "missing-chunk"
        with patch.object(self.runtime, "get_document", return_value=snapshot):
            result = self._search(index_layer="high_precision")
        self.assertFalse(result["index_layer_available"])
        self.assertEqual(result["items"], [])

    def test_publication_switch_after_snapshot_does_not_relabel_or_mix_hits(self):
        self._submit("EARLIER")
        original = self.runtime.get_document
        snapshot = original(doc_id="manual")
        self._submit("CURRENT")
        with patch.object(self.runtime, "get_document", return_value=snapshot) as read:
            result = self._search(index_layer="high_precision")
            read.assert_called_once()
        self.assertEqual(result["publication"], snapshot["publication"])
        self.assertTrue(result["items"])
        self.assertTrue(all("EARLIER" in hit["text"] for hit in result["items"]))
        current = self._search(index_layer="high_precision")
        self.assertEqual(current["publication"]["publication_generation"], 2)
        self.assertTrue(current["items"])
        self.assertTrue(all("CURRENT" in hit["text"] for hit in current["items"]))
        for endpoint in ("search", "structure-search", "tasks/search"):
            with self.subTest(endpoint=endpoint):
                stale = self.client.get(
                    f"/v1/parse/documents/manual/{endpoint}",
                    params={"q": "inspection", "run_id": snapshot["publication"]["served_run_id"]},
                )
                self.assertEqual(stale.status_code, 409)
                self.assertEqual(stale.json()["code"], "publication_rejected_stale")
                pinned = self._search(endpoint, run_id=current["publication"]["served_run_id"])
                self.assertEqual(pinned["publication"], current["publication"])

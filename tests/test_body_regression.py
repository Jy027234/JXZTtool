from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from parsecore.models import Block, BlockType
from tools.body_regression import check_blocks, load_windows, run


def paragraph(text, **metadata):
    return Block(block_id="p", doc_id="doc", type=BlockType.PARAGRAPH, content=text, metadata=metadata)


class BodyRegressionTests(unittest.TestCase):
    def test_parser_error_is_identified_by_source_page_without_leaking_text(self):
        documents = load_windows()[:1]
        config = documents[0]
        parser = Mock()
        parser.parse.side_effect = RuntimeError("sensitive source")
        with TemporaryDirectory() as tmp, patch("tools.body_regression.create_pdf_part_files"), patch(
            "tools.body_regression.file_sha256", return_value=config["sha256"]
        ):
            (Path(tmp) / config["source"]).touch()
            report = run(documents, Path(tmp), parser)
        self.assertEqual(report["status"], "failed")
        self.assertEqual([row["page"] for row in report["windows"]], [34, 264])
        self.assertNotIn("sensitive source", str(report))
        self.assertEqual(report["windows"][0]["issues"][0]["reason"], "parse_failed")

    def test_reviewed_windows_load_offline_and_fail_closed_without_samples(self):
        documents = load_windows()
        self.assertEqual(len(documents), 4)
        self.assertEqual(sum(len(doc["windows"]) for doc in documents), 10)
        report = run(documents, None, None)
        self.assertEqual(report["status"], "unverified")
        self.assertEqual([row["reason"] for row in report["windows"]], ["fixture_missing"] * 4)
        with TemporaryDirectory() as tmp:
            (Path(tmp) / documents[0]["source"]).write_bytes(b"wrong document")
            report = run(documents, Path(tmp), None)
            self.assertEqual(report["windows"][0]["reason"], "hash_drift")

    def test_anchors_detect_lost_duplicated_reordered_split_or_merged_body(self):
        window = {"anchors": ["1.scope", "25mm"], "counts": [1, 2], "separate": True}
        for texts, reason in (
            (["1. Scope", "25 mm and 25mm"], None),
            (["1. Scope", "25 m and 25mm"], "anchor_count"),
            (["1. Scope", "25mm 25mm 25mm"], "anchor_count"),
            (["25mm and 25mm", "1. Scope"], "anchor_order"),
            (["1.", "Scope", "25mm 25mm"], "anchor_count"),
            (["1. Scope 25mm 25mm"], "merged_sections"),
        ):
            with self.subTest(texts=texts):
                issues = check_blocks([paragraph(t) for t in texts], window)
                self.assertEqual([item["reason"] for item in issues], [reason] if reason else [])

    def test_non_body_text_does_not_fill_a_gap_and_ocr_failure_is_reported(self):
        window = {"anchors": ["total"], "counts": [1], "ocr": True,
                  "kinds": ["paragraph", "table"]}
        table = Block(block_id="t", doc_id="doc", type=BlockType.TABLE, content="total", metadata={})
        body = paragraph("rest", ocr_region_failures=[{"reason": "empty_ocr_text"}])
        issues = check_blocks([table, body], window)
        self.assertEqual({item["reason"] for item in issues},
                         {"anchor_count", "block_order", "ocr_not_applied", "ocr_incomplete"})

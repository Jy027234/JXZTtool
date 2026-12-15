from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from parsecore.garble import detect_page_garble_reason
from parsecore.ir import rag_coverage_quality_payload
from parsecore.models import Block, BlockType, Chunk, ParseRequest
from parsecore.parsers import TextParser
from parsecore.pipelines import (
    DocumentArtifactItem,
    _build_document_items,
    _build_manual_anatomy,
    _build_structure_quality,
    _infer_manual_role,
)
from parsecore.quality import (
    evaluate_blocks,
    evaluate_chunk_embeddings,
    evaluate_layout_signals,
    evaluate_parse_quality,
    evaluate_projected_parse_quality,
)


class StructuralAuditArtifactQualityTests(unittest.TestCase):
    def test_empty_page_artifact_counts_as_page_but_not_short_content(self) -> None:
        blocks = [
            Block(
                block_id="blk-short",
                doc_id="doc-audit",
                type=BlockType.PARAGRAPH,
                content="short",
                metadata={"page": 1},
            ),
            Block(
                block_id="blk-long",
                doc_id="doc-audit",
                type=BlockType.PARAGRAPH,
                content="This content is long enough.",
                metadata={"page": 1},
            ),
            Block(
                block_id="blk-empty-page",
                doc_id="doc-audit",
                type=BlockType.PARAGRAPH,
                content="",
                metadata={
                    "page": 2,
                    "semantic_role": "parse_artifact",
                    "index_policy": "skip",
                    "missing_reason": "page_without_extractable_content",
                },
            ),
        ]

        report = evaluate_blocks(blocks)

        self.assertEqual(report.total_blocks, 2)
        self.assertEqual(report.page_count, 2)
        self.assertEqual(report.very_short_ratio, 0.5)
        empty_page = next(page for page in report.pages if page.page_number == 2)
        self.assertEqual(empty_page.block_count, 0)
        self.assertEqual(empty_page.very_short_ratio, 0.0)

    def test_cross_page_span_does_not_turn_every_table_page_into_content_evidence(self) -> None:
        blocks = [
            Block(
                block_id="blk-table",
                doc_id="doc-cross-page",
                type=BlockType.TABLE,
                content="Table body",
                metadata={
                    "page": 4,
                    "page_span": [4, 6],
                    "cells": [["Header"], ["Value"]],
                },
            ),
            Block(
                block_id="blk-paragraph",
                doc_id="doc-cross-page",
                type=BlockType.PARAGRAPH,
                content="Continues on the next page",
                metadata={
                    "page": 4,
                    "page_span": [4, 5],
                    "lines": [{"page_number": 5, "text": "Continues on the next page"}],
                },
            ),
        ]

        report = evaluate_blocks(blocks, source_pdf_page_count=6)

        # Historical page_count remains based on block home pages.
        self.assertEqual(report.page_count, 1)
        self.assertEqual(report.block_home_page_count, 1)
        self.assertEqual(report.block_home_page_numbers, (4,))
        self.assertEqual(report.span_covered_page_count, 3)
        self.assertEqual(report.span_covered_page_numbers, (4, 5, 6))
        self.assertEqual(report.cross_page_block_count, 2)
        self.assertEqual(report.cross_page_coverage_page_count, 2)
        self.assertEqual(report.content_evidence_page_numbers, (4, 5))
        self.assertEqual(report.span_only_page_numbers, (6,))
        self.assertEqual(report.pages_without_content_evidence, (1, 2, 3, 6))
        self.assertEqual(report.uncovered_source_page_numbers, (1, 2, 3))

    def test_automatic_title_and_image_placeholder_are_not_body_evidence(self) -> None:
        blocks = [
            Block(
                block_id="doc-title",
                doc_id="doc-title",
                type=BlockType.TITLE,
                content="input-file.pdf",
                metadata={"page": 1, "semantic_role": "title"},
            ),
            Block(
                block_id="blk-figure",
                doc_id="doc-title",
                type=BlockType.IMAGE,
                content="figure",
                metadata={"page": 2, "semantic_role": "image"},
            ),
        ]

        report = evaluate_blocks(blocks, source_pdf_page_count=2)

        self.assertEqual(report.content_evidence_page_numbers, ())
        self.assertEqual(report.figure_page_numbers, (2,))
        self.assertEqual(report.source_evidence_page_count, 1)
        self.assertEqual(report.pages_without_content_evidence, (1, 2))

    def test_structure_quality_separates_audit_artifacts_from_noise(self) -> None:
        items = (
            DocumentArtifactItem(
                item_id="itm-content",
                block_ids=("blk-content",),
                kind="paragraph",
                semantic_role="paragraph",
                text="Useful body content",
                page_number=1,
            ),
            # An audit placeholder keeps the form of the content it stands in for
            # (a paragraph); only its role says it is not real content.
            DocumentArtifactItem(
                item_id="itm-empty-page",
                block_ids=("blk-empty-page",),
                kind="paragraph",
                semantic_role="parse_artifact",
                text="",
                page_number=2,
                metadata={
                    "index_policy": "skip",
                    "missing_reason": "page_without_extractable_content",
                },
            ),
        )

        quality = _build_structure_quality(items)

        self.assertEqual(quality["noise_ratio"], 0.0)
        self.assertEqual(quality["counts"]["total_items"], 2)
        self.assertEqual(quality["counts"]["quality_denominator_items"], 1)
        self.assertEqual(quality["counts"]["audit_artifact_items"], 1)

    def test_ocr_empty_text_artifact_is_excluded_by_both_quality_consumers(self) -> None:
        block = Block(
            block_id="blk-ocr-empty",
            doc_id="doc-audit-ocr",
            type=BlockType.PARAGRAPH,
            content="",
            metadata={
                "page": 1,
                "semantic_role": "parse_artifact",
                "index_policy": "skip",
                "missing_reason": "ocr_empty_text",
            },
        )
        item = DocumentArtifactItem(
            item_id="itm-ocr-empty",
            block_ids=("blk-ocr-empty",),
            kind="paragraph",
            semantic_role="parse_artifact",
            text="",
            page_number=1,
            metadata={"index_policy": "skip", "missing_reason": "ocr_empty_text"},
        )

        self.assertEqual(evaluate_blocks([block]).total_blocks, 0)
        quality = _build_structure_quality((item,))
        self.assertEqual(quality["counts"]["quality_denominator_items"], 0)
        self.assertEqual(quality["counts"]["audit_artifact_items"], 1)

    def test_content_with_similar_metadata_stays_in_quality_denominators(self) -> None:
        block = Block(
            block_id="blk-user-content",
            doc_id="doc-audit-content",
            type=BlockType.PARAGRAPH,
            content="Ordinary user-authored content.",
            metadata={
                "page": 1,
                "semantic_role": "paragraph",
                "index_policy": "skip",
                "missing_reason": "ocr_empty_text",
            },
        )
        item = DocumentArtifactItem(
            item_id="itm-user-content",
            block_ids=("blk-user-content",),
            kind="paragraph",
            semantic_role="paragraph",
            text="Ordinary user-authored content.",
            page_number=1,
            metadata={"index_policy": "skip", "missing_reason": "ocr_empty_text"},
        )

        self.assertEqual(evaluate_blocks([block]).total_blocks, 1)
        quality = _build_structure_quality((item,))
        self.assertEqual(quality["counts"]["quality_denominator_items"], 1)
        self.assertEqual(quality["counts"]["audit_artifact_items"], 0)


class ManualHeadingStructureQualityTests(unittest.TestCase):
    @staticmethod
    def _item(item_id: str, text: str, *, metadata: dict[str, object] | None = None) -> DocumentArtifactItem:
        return DocumentArtifactItem(
            item_id=item_id,
            block_ids=(f"blk-{item_id}",),
            kind="paragraph",
            semantic_role="paragraph",
            text=text,
            page_number=1,
            metadata=metadata or {},
        )

    def test_text_and_markdown_keep_bare_numbered_chapters_and_body_binding(self) -> None:
        headings = ("1 Introduction", "2 Scope of Work")
        body = "This section explains the inspection procedure and its acceptance criteria."
        for extension, media_type, prefix in (
            (".txt", "text/plain", ""),
            (".md", "text/markdown", "# "),
        ):
            with self.subTest(extension=extension), TemporaryDirectory() as directory:
                source = Path(directory) / f"manual{extension}"
                source.write_text(
                    "\n\n".join(f"{prefix}{heading}\n\n{body}" for heading in headings),
                    encoding="utf-8",
                )
                blocks = TextParser(media_types=[media_type], extensions=[extension]).parse(
                    ParseRequest(doc_id="manual", file_path=str(source), media_type=media_type)
                )
                items = _build_document_items(blocks)
                anatomy = _build_manual_anatomy(items)
                quality = _build_structure_quality(items)

                self.assertEqual([entry["text"] for entry in anatomy["chapter_tree"]], list(headings))
                self.assertEqual(quality["counts"]["body_like_headings"], 2)
                self.assertEqual(quality["heading_body_binding_rate"], 1.0)
                self.assertEqual(sum(block.content == body for block in blocks), 2)

    def test_manual_heading_inference_skips_product_ids_and_revision_annotations(self) -> None:
        product_id = self._item("product-id", "320-366-701-0")
        product_id_with_heading = self._item(
            "product-id-heading",
            "320-366-701-0\nASSEMBLY (INCLUDING STORAGE)",
        )
        revision_markers = (
            self._item("sb-pre", "R PRE SB 73-046"),
            self._item("sb-branch", '5 Branch "ABCDEF". R'),
            self._item("sb-branch-letter", 'R 5.A. Branch "ABCEF".'),
            self._item("sb-post", "R POST SB 73-046"),
        )
        ordinary_headings = (
            self._item("numbered-heading", "7.1 Maintenance License"),
            self._item("chapter-heading", "Chapter IV Maintenance"),
            self._item("chinese-heading", "第2章范围"),
            self._item("appendix-heading", "APPENDIX A Reference Table"),
        )
        procedure_steps = (
            self._item("procedure-step", "1 Adjust the positioner of the turret"),
            self._item("remove-cover", "2 Remove the cover"),
            self._item("tighten-screws", "3 Tighten the screws."),
        )

        self.assertIsNone(_infer_manual_role(product_id))
        self.assertEqual(_infer_manual_role(product_id_with_heading), "body_section")
        self.assertEqual(
            [_infer_manual_role(item) for item in revision_markers],
            ["revision_record", None, None, "revision_record"],
        )
        self.assertEqual(
            [_infer_manual_role(item) for item in ordinary_headings],
            ["body_section", "body_section", "body_section", "appendix"],
        )
        self.assertEqual([_infer_manual_role(item) for item in procedure_steps], [None, None, None])

    def test_first_line_heading_with_inline_body_is_bound_even_for_long_blocks(self) -> None:
        item = self._item(
            "storage",
            "2. Storage.\nThis paragraph shows the steps necessary to put the electrical harness "
            "in a container for storage before or after use.",
        )

        quality = _build_structure_quality((item,))

        self.assertEqual(quality["counts"]["body_like_headings"], 1)
        self.assertEqual(quality["heading_body_binding_rate"], 1.0)

    def test_adjacent_pure_headings_do_not_satisfy_body_binding(self) -> None:
        items = (
            self._item("assembly", "1. Assembly."),
            self._item("revision-marker", "R PRE SB 73-046"),
            self._item("storage", "2. Storage."),
        )

        quality = _build_structure_quality(items)

        self.assertEqual(quality["counts"]["body_like_headings"], 2)
        self.assertEqual(quality["heading_body_binding_rate"], 0.0)

    def test_manual_page_with_subsection_body_counts_only_the_inline_sections(self) -> None:
        items = (
            self._item(
                "assembly-title",
                "320-366-701-0\nASSEMBLY (INCLUDING STORAGE)",
            ),
            self._item("assembly-subsection", "1. Assembly.\nNot applicable."),
            self._item(
                "storage-subsection",
                "2. Storage.\nThis paragraph shows the steps necessary to put the harness in storage.",
            ),
        )

        quality = _build_structure_quality(items)

        self.assertEqual(quality["counts"]["body_like_headings"], 3)
        self.assertAlmostEqual(quality["heading_body_binding_rate"], 2 / 3, places=3)


class EvaluateChunkEmbeddingsTests(unittest.TestCase):
    def test_reports_embedding_coverage_and_mean_norm(self) -> None:
        chunks = [
            Chunk(
                chunk_id="chk-1",
                doc_id="doc-1",
                block_ids=("blk-1",),
                text="alpha",
                embedding=(3.0, 4.0),
            ),
            Chunk(
                chunk_id="chk-2",
                doc_id="doc-1",
                block_ids=("blk-2",),
                text="beta",
                embedding=None,
            ),
        ]

        report = evaluate_chunk_embeddings(chunks)

        self.assertEqual(report.total_chunks, 2)
        self.assertEqual(report.embedded_chunks, 1)
        self.assertAlmostEqual(report.embedded_chunk_ratio, 0.5)
        self.assertAlmostEqual(report.mean_embedding_dim_norm, 5.0)


class EvaluateLayoutSignalsTests(unittest.TestCase):
    def test_reports_ocr_attempt_and_failure_signals(self) -> None:
        blocks = [
            Block(
                block_id="blk-1",
                doc_id="doc-1",
                type=BlockType.PARAGRAPH,
                content="native text kept",
                metadata={
                    "page": 1,
                    "layout_source": "pdfplumber",
                    "ocr_attempted": True,
                    "ocr_attempt_reason": "empty_text",
                    "ocr_error_reason": "provider_request_failed",
                },
            ),
            Block(
                block_id="blk-2",
                doc_id="doc-1",
                type=BlockType.PARAGRAPH,
                content="ocr recovered text",
                metadata={
                    "page": 2,
                    "layout_source": "pdfplumber",
                    "ocr_attempted": True,
                    "ocr_attempt_reason": "cid_dense",
                    "ocr_fallback_used": True,
                    "ocr_fallback_reason": "cid_dense",
                },
            ),
        ]

        report = evaluate_layout_signals(blocks)

        self.assertEqual(report.pages_with_layout_metadata, 2)
        self.assertEqual(report.ocr_attempted_pages, 2)
        self.assertEqual(report.ocr_attempted_blocks, 2)
        self.assertEqual(report.ocr_fallback_pages, 1)
        self.assertEqual(report.ocr_fallback_blocks, 1)
        self.assertEqual(report.ocr_failed_pages, 1)
        self.assertEqual(report.ocr_failed_blocks, 1)
        self.assertEqual(report.layout_elapsed_s, 0.0)
        self.assertEqual(report.ocr_total_elapsed_s, 0.0)

    def test_aggregates_page_level_ocr_timing_once_per_page(self) -> None:
        blocks = [
            Block(
                block_id="blk-1",
                doc_id="doc-1",
                type=BlockType.PARAGRAPH,
                content="page one first block",
                metadata={
                    "page": 1,
                    "layout_source": "pdfplumber",
                    "layout_elapsed_s": 1.5,
                    "ocr_attempted": True,
                    "ocr_render_elapsed_s": 2.0,
                    "ocr_input_prepare_elapsed_s": 0.01,
                    "ocr_engine_exec_elapsed_s": 2.99,
                    "ocr_call_elapsed_s": 3.0,
                    "ocr_provider_elapsed_s": 2.5,
                    "ocr_provider_det_elapsed_s": 0.4,
                    "ocr_provider_cls_elapsed_s": 0.1,
                    "ocr_provider_rec_elapsed_s": 2.0,
                    "ocr_provider_crop_count": 12,
                    "ocr_provider_cls_rotate_positive_count": 3,
                    "ocr_provider_cls_rotate_high_count": 1,
                    "ocr_postprocess_elapsed_s": 0.5,
                    "ocr_total_elapsed_s": 5.5,
                },
            ),
            Block(
                block_id="blk-2",
                doc_id="doc-1",
                type=BlockType.TABLE,
                content="page one table",
                metadata={
                    "page": 1,
                    "layout_source": "pdfplumber",
                    "layout_elapsed_s": 1.5,
                    "ocr_attempted": True,
                    "ocr_render_elapsed_s": 2.0,
                    "ocr_input_prepare_elapsed_s": 0.01,
                    "ocr_engine_exec_elapsed_s": 2.99,
                    "ocr_call_elapsed_s": 3.0,
                    "ocr_provider_elapsed_s": 2.5,
                    "ocr_provider_det_elapsed_s": 0.4,
                    "ocr_provider_cls_elapsed_s": 0.1,
                    "ocr_provider_rec_elapsed_s": 2.0,
                    "ocr_provider_crop_count": 12,
                    "ocr_provider_cls_rotate_positive_count": 3,
                    "ocr_provider_cls_rotate_high_count": 1,
                    "ocr_postprocess_elapsed_s": 0.5,
                    "ocr_total_elapsed_s": 5.5,
                },
            ),
            Block(
                block_id="blk-3",
                doc_id="doc-1",
                type=BlockType.PARAGRAPH,
                content="page two block",
                metadata={
                    "page": 2,
                    "layout_source": "pdfplumber",
                    "layout_elapsed_s": 0.75,
                    "ocr_attempted": True,
                    "ocr_engine_init_elapsed_s": 0.2,
                    "ocr_render_elapsed_s": 1.0,
                    "ocr_input_prepare_elapsed_s": 0.02,
                    "ocr_engine_exec_elapsed_s": 3.98,
                    "ocr_call_elapsed_s": 4.0,
                    "ocr_provider_elapsed_s": 3.5,
                    "ocr_provider_det_elapsed_s": 0.6,
                    "ocr_provider_cls_elapsed_s": 0.2,
                    "ocr_provider_rec_elapsed_s": 2.7,
                    "ocr_provider_crop_count": 8,
                    "ocr_provider_cls_rotate_positive_count": 2,
                    "ocr_provider_cls_rotate_high_count": 0,
                    "ocr_postprocess_elapsed_s": 0.25,
                    "ocr_total_elapsed_s": 5.25,
                },
            ),
        ]

        report = evaluate_layout_signals(blocks)

        self.assertAlmostEqual(report.layout_elapsed_s, 2.25)
        self.assertAlmostEqual(report.ocr_engine_init_elapsed_s, 0.2)
        self.assertAlmostEqual(report.ocr_render_elapsed_s, 3.0)
        self.assertAlmostEqual(report.ocr_input_prepare_elapsed_s, 0.03)
        self.assertAlmostEqual(report.ocr_engine_exec_elapsed_s, 6.97)
        self.assertAlmostEqual(report.ocr_call_elapsed_s, 7.0)
        self.assertAlmostEqual(report.ocr_provider_elapsed_s, 6.0)
        self.assertAlmostEqual(report.ocr_provider_det_elapsed_s, 1.0)
        self.assertAlmostEqual(report.ocr_provider_cls_elapsed_s, 0.3)
        self.assertAlmostEqual(report.ocr_provider_rec_elapsed_s, 4.7)
        self.assertEqual(report.ocr_provider_crop_count, 20)
        self.assertEqual(report.ocr_provider_cls_rotate_positive_count, 5)
        self.assertEqual(report.ocr_provider_cls_rotate_high_count, 1)
        self.assertAlmostEqual(report.ocr_postprocess_elapsed_s, 0.75)
        self.assertAlmostEqual(report.ocr_total_elapsed_s, 10.75)
        self.assertAlmostEqual(report.max_ocr_page_elapsed_s, 5.5)
        self.assertEqual(len(report.ocr_page_signals), 2)
        hot_page = report.ocr_hot_pages(top=1)[0]
        self.assertEqual(hot_page.page_number, 1)
        self.assertAlmostEqual(hot_page.cls_rotate_high_ratio, 1 / 12)
        sparse_page = report.ocr_sparse_cls_pages(top=1)[0]
        self.assertEqual(sparse_page.page_number, 2)
        self.assertAlmostEqual(sparse_page.cls_rotate_high_ratio, 0.0)


class ParseQualityDualMetricsTests(unittest.TestCase):
    def test_raw_quality_can_flag_cid_but_output_quality_can_be_clean(self) -> None:
        cid_text = " ".join("(cid:12)" for _ in range(240))
        blocks = [
            Block(
                block_id="blk-raw-cid",
                doc_id="doc-quality",
                type=BlockType.PARAGRAPH,
                content=cid_text,
                metadata={"page": 1},
            )
        ]

        raw_quality = evaluate_parse_quality(blocks)
        output_quality = evaluate_projected_parse_quality(
            [
                {
                    "page_number": 1,
                    "text": "Recovered readable OCR text.",
                }
            ]
        )

        self.assertIn("cid_garble", raw_quality.flags)
        self.assertEqual(raw_quality.recommended_action, "retry_with_ocr")
        self.assertNotIn("cid_garble", output_quality.flags)
        self.assertIsNone(output_quality.recommended_action)

    def test_detects_pdf_name_dense_reason(self) -> None:
        noisy = " /0 /1 /2 /i255 /i128 /9 /8 /7 /6 " * 8
        reason = detect_page_garble_reason(
            noisy,
            min_cid_tokens=5,
            min_cid_char_ratio=0.12,
        )
        self.assertEqual(reason, "pdf_name_dense")

    def test_parse_quality_exposes_pdf_name_token_count(self) -> None:
        noisy = " /0 /1 /2 /i255 /i128 /9 /8 /7 /6 " * 16
        blocks = [
            Block(
                block_id="blk-pdf-name",
                doc_id="doc-pdf-name",
                type=BlockType.PARAGRAPH,
                content=noisy,
                metadata={"page": 1},
            )
        ]

        quality = evaluate_parse_quality(blocks)
        self.assertGreater(quality.total_pdf_name_tokens, 0)
        self.assertIn("pdf_name_garble", quality.flags)


class RagCoverageQualitySignalTests(unittest.TestCase):
    """P2-T12: lock down the 5 rag_* quality signal flag names and gate mapping."""

    RAG_FLAGS = frozenset({
        "rag_empty_text_page",
        "rag_units_without_chunks",
        "rag_chunks_not_embedded",
        "rag_table_without_unit",
        "rag_figure_caption_missing",
    })

    def test_clean_document_has_no_rag_flags(self) -> None:
        summary = {
            "total_pages": 3,
            "pages_missing_rag_units": 0,
            "pages_missing_chunks": 0,
            "pages_chunks_not_embedded": 0,
            "pages_with_coverage_gaps": 0,
            "pages_table_without_units": 0,
            "pages_figure_caption_missing": 0,
            "unit_chunk_coverage_ratio": 1.0,
        }
        result = rag_coverage_quality_payload(summary)
        self.assertEqual(result["flags"], [])
        self.assertEqual(result["gate"], "accept")
        self.assertIsNone(result.get("recommended_action"))

    def test_rag_empty_text_page_flag(self) -> None:
        summary = {
            "total_pages": 2,
            "pages_missing_rag_units": 1,
            "pages_missing_chunks": 0,
            "pages_chunks_not_embedded": 0,
            "pages_with_coverage_gaps": 1,
            "pages_table_without_units": 0,
            "pages_figure_caption_missing": 0,
            "unit_chunk_coverage_ratio": 1.0,
        }
        result = rag_coverage_quality_payload(summary)
        self.assertIn("rag_empty_text_page", result["flags"])
        self.assertEqual(result["gate"], "manual_review")
        self.assertEqual(result["recommended_action"], "review_parse_ir")

    def test_rag_units_without_chunks_flag(self) -> None:
        summary = {
            "total_pages": 2,
            "pages_missing_rag_units": 0,
            "pages_missing_chunks": 1,
            "pages_chunks_not_embedded": 0,
            "pages_with_coverage_gaps": 1,
            "pages_table_without_units": 0,
            "pages_figure_caption_missing": 0,
            "unit_chunk_coverage_ratio": 0.5,
        }
        result = rag_coverage_quality_payload(summary)
        self.assertIn("rag_units_without_chunks", result["flags"])
        self.assertEqual(result["gate"], "accept_with_warning")
        self.assertEqual(result["recommended_action"], "rechunk_document")

    def test_rag_chunks_not_embedded_flag(self) -> None:
        summary = {
            "total_pages": 2,
            "pages_missing_rag_units": 0,
            "pages_missing_chunks": 0,
            "pages_chunks_not_embedded": 1,
            "pages_with_coverage_gaps": 1,
            "pages_table_without_units": 0,
            "pages_figure_caption_missing": 0,
            "unit_chunk_coverage_ratio": 1.0,
        }
        result = rag_coverage_quality_payload(summary)
        self.assertIn("rag_chunks_not_embedded", result["flags"])
        self.assertEqual(result["gate"], "accept_with_warning")
        self.assertEqual(result["recommended_action"], "reembed_document")

    def test_rag_table_without_unit_flag(self) -> None:
        summary = {
            "total_pages": 2,
            "pages_missing_rag_units": 0,
            "pages_missing_chunks": 0,
            "pages_chunks_not_embedded": 0,
            "pages_with_coverage_gaps": 1,
            "pages_table_without_units": 1,
            "pages_figure_caption_missing": 0,
            "unit_chunk_coverage_ratio": 1.0,
        }
        result = rag_coverage_quality_payload(summary)
        self.assertIn("rag_table_without_unit", result["flags"])
        self.assertEqual(result["gate"], "accept_with_warning")
        self.assertEqual(result["recommended_action"], "local_provider_rerun")

    def test_rag_figure_caption_missing_flag(self) -> None:
        summary = {
            "total_pages": 2,
            "pages_missing_rag_units": 0,
            "pages_missing_chunks": 0,
            "pages_chunks_not_embedded": 0,
            "pages_with_coverage_gaps": 1,
            "pages_table_without_units": 0,
            "pages_figure_caption_missing": 1,
            "unit_chunk_coverage_ratio": 1.0,
        }
        result = rag_coverage_quality_payload(summary)
        self.assertIn("rag_figure_caption_missing", result["flags"])
        self.assertEqual(result["gate"], "accept_with_warning")
        self.assertEqual(result["recommended_action"], "review_parse_ir")

    def test_all_five_rag_flag_names_are_stable(self) -> None:
        """Ensure the 5 rag_* flag names are exactly as documented."""
        produced_flags = set()
        for key, flag in [
            ("pages_missing_rag_units", "rag_empty_text_page"),
            ("pages_missing_chunks", "rag_units_without_chunks"),
            ("pages_chunks_not_embedded", "rag_chunks_not_embedded"),
            ("pages_table_without_units", "rag_table_without_unit"),
            ("pages_figure_caption_missing", "rag_figure_caption_missing"),
        ]:
            summary = {
                "total_pages": 1,
                "pages_missing_rag_units": 0,
                "pages_missing_chunks": 0,
                "pages_chunks_not_embedded": 0,
                "pages_with_coverage_gaps": 1,
                "pages_table_without_units": 0,
                "pages_figure_caption_missing": 0,
                "unit_chunk_coverage_ratio": 1.0,
                key: 1,
            }
            result = rag_coverage_quality_payload(summary)
            produced_flags.update(result["flags"])
        self.assertEqual(produced_flags, self.RAG_FLAGS)


if __name__ == "__main__":
    unittest.main()

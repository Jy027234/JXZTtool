"""Regression baseline runner (Phase C3).

Replaces the legacy-vs-ParseCore compare flow with a self-contained baseline
report that depends only on ParseCore's own structural self-check
(``parsecore.quality``) and runtime metrics. Layout-side signals are also
serialized as informational fields, but they do not participate in failure
budgets.

Usage::

    # 1. Establish baseline on a fixture set, write JSON snapshot.
    python tools/regression_baseline.py save \\
        --pdf D:\\app\\uploads\\36d65cd6b61346e28e97dbaf829646de.pdf \\
        --out var/regression/baseline.json

    # 2. After a code change, re-run on the same fixtures and diff.
    python tools/regression_baseline.py check \\
        --pdf D:\\app\\uploads\\36d65cd6b61346e28e97dbaf829646de.pdf \\
        --baseline var/regression/baseline.json

    # 3. Run the fixed regression batch.
    python tools/regression_baseline.py check-suite \
        --suite var/regression/suite.json

The "check" mode exits non-zero when any guarded metric drifts beyond the
configured budget, so it is suitable as a CI gate.

``check-suite`` first validates the suite corpus with the shared
``tools/corpus_manifest.py`` validator: disabled entries are never read, a
blank/directory/missing baseline and an empty fixture set are reported as
unverified instead of being silently skipped, and fixture hash drift is
surfaced.  Pass ``--require-verified-corpus`` to turn any unverified entry
into a non-zero exit (release acceptance mode).

Guard budgets (tunable via CLI):
    --max-very-short-delta        absolute delta on very_short_ratio
    --max-block-count-delta-pct   relative drift on total_blocks (e.g. 0.05)
    --max-page-count-delta        absolute delta on page_count
    --max-numeric-heavy-delta     absolute delta on numeric_heavy_total
    --max-header-footer-delta     absolute delta on suspected_header_footer_total
    --max-directory-recognition-drop    maximum allowed drop in TOC/LEP recognition rate
    --max-chapter-coverage-drop         maximum allowed drop in chapter coverage rate
    --max-noise-ratio-increase          maximum allowed increase in structure noise ratio
    --max-heading-body-binding-drop     maximum allowed drop in heading-body binding rate
    --max-evidence-binding-strength-drop maximum allowed drop in evidence binding strength
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_ROOT_ENV = "PARSECORE_REGRESSION_FIXTURE_ROOT"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from parsecore.bootstrap import build_runtime  # noqa: E402
from parsecore.models import ParseRequest  # noqa: E402
from parsecore.quality import (  # noqa: E402
    StructuralQualityReport,
    evaluate_blocks,
    evaluate_chunk_embeddings,
    evaluate_layout_signals,
)
from tools import corpus_manifest  # noqa: E402


def _resolve_path(base_dir: Path, raw_path: str) -> Path:
    return corpus_manifest.resolve_path(base_dir, raw_path)


def _resolve_fixture_root(
    raw_root: str | None,
    *,
    env_name: str = FIXTURE_ROOT_ENV,
) -> Path | None:
    return corpus_manifest.resolve_fixture_root(raw_root, env_name=env_name)


def _fixture_relative_path(fixture: Path, fixture_root: Path | None) -> str | None:
    if fixture_root is None:
        return None
    try:
        return fixture.resolve().relative_to(fixture_root.resolve()).as_posix()
    except ValueError:
        return None


def _fixture_record(fixture: Path, fixture_root: Path | None) -> dict[str, Any]:
    payload = {
        "fixture": str(fixture),
        "fixture_name": fixture.name,
    }
    relative_path = _fixture_relative_path(fixture, fixture_root)
    if relative_path:
        payload["fixture_relative_path"] = relative_path
    # Record the sample digest so later runs can detect a swapped/edited
    # fixture instead of silently comparing metrics across different documents.
    digest = corpus_manifest.fixture_digest(fixture)
    if digest:
        payload.update(digest)
    return payload


def _resolve_fixture_entry_path(
    entry: dict[str, Any],
    *,
    baseline_dir: Path,
    fixture_root: Path | None,
    fixture_root_env: str | None = None,
) -> Path:
    return corpus_manifest.resolve_fixture_entry_path(
        entry,
        baseline_dir=baseline_dir,
        fixture_root=fixture_root,
        fixture_root_env=fixture_root_env,
    )


def _detect_media_type(path: Path) -> str | None:
    suffix = path.suffix.lower()
    return {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".txt": "text/plain",
        ".md": "text/markdown",
        ".csv": "text/csv",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
    }.get(suffix)


def _report_to_dict(report: StructuralQualityReport, *, top_pages: int) -> dict[str, Any]:
    noisy = [dataclasses.asdict(page) for page in report.noisy_pages(top=top_pages)]
    return {
        "total_blocks": report.total_blocks,
        "page_count": report.page_count,
        "source_pdf_page_count": report.source_pdf_page_count,
        "block_home_page_count": report.block_home_page_count,
        "span_covered_page_count": report.span_covered_page_count,
        "cross_page_block_count": report.cross_page_block_count,
        "cross_page_coverage_page_count": report.cross_page_coverage_page_count,
        "span_only_page_count": report.span_only_page_count,
        "content_evidence_page_count": report.content_evidence_page_count,
        "source_evidence_page_count": report.source_evidence_page_count,
        "figure_page_count": report.figure_page_count,
        "span_only_page_numbers": list(report.span_only_page_numbers),
        "pages_without_content_evidence": list(report.pages_without_content_evidence),
        "uncovered_source_page_numbers": list(report.uncovered_source_page_numbers),
        "median_block_length": report.median_block_length,
        "very_short_ratio": report.very_short_ratio,
        "suspected_header_footer_total": report.suspected_header_footer_total,
        "numeric_heavy_total": report.numeric_heavy_total,
        "long_block_total": report.long_block_total,
        "noisy_pages": noisy,
    }


def _source_pdf_page_count(path: Path) -> int | None:
    """Return physical PDF pages when the local reader can inspect the file."""

    if path.suffix.casefold() != ".pdf":
        return None
    try:
        from pypdf import PdfReader

        return len(PdfReader(str(path)).pages)
    except Exception:  # pragma: no cover - damaged/unsupported PDFs
        return None


def _layout_signals_to_dict(layout_signals: Any, *, top_pages: int) -> dict[str, Any]:
    payload = dataclasses.asdict(layout_signals)
    payload.pop("ocr_page_signals", None)
    payload["ocr_hot_pages"] = [
        dataclasses.asdict(page) for page in layout_signals.ocr_hot_pages(top=top_pages)
    ]
    payload["ocr_sparse_cls_pages"] = [
        dataclasses.asdict(page)
        for page in layout_signals.ocr_sparse_cls_pages(top=top_pages)
    ]
    return payload


def _format_ocr_page_signal(page: dict[str, Any]) -> str:
    crop_count = int(page.get("ocr_provider_crop_count", 0) or 0)
    rotate_high_count = int(page.get("ocr_provider_cls_rotate_high_count", 0) or 0)
    return (
        f"p{int(page.get('page_number', 0))}"
        f":total={float(page.get('ocr_total_elapsed_s', 0.0)):.3f}s"
        f",engine={float(page.get('ocr_engine_exec_elapsed_s', 0.0)):.3f}s"
        f",cls={float(page.get('ocr_provider_cls_elapsed_s', 0.0)):.3f}s"
        f",crops={crop_count}"
        f",hi={rotate_high_count}/{crop_count}"
        f"({float(page.get('cls_rotate_high_ratio', 0.0)):.1%})"
    )


def _embedding_quality_to_dict(embedding_quality: Any) -> dict[str, Any]:
    return dataclasses.asdict(embedding_quality)


def _safe_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_table_cells(raw_cells: Any) -> list[list[str]]:
    if not isinstance(raw_cells, list):
        return []
    rows: list[list[str]] = []
    for row in raw_cells:
        if not isinstance(row, list):
            continue
        normalized_row = ["" if cell is None else str(cell).strip() for cell in row]
        if any(cell for cell in normalized_row):
            rows.append(normalized_row)
    return rows


def _looks_like_markdown_table(text: str) -> bool:
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    if len(lines) < 2:
        return False
    if not all(line.startswith("|") and line.endswith("|") for line in lines[:2]):
        return False
    separator = lines[1].replace("|", " ").replace(":", " ").replace("-", " ").strip()
    return separator == ""


def _looks_like_tsv_table(text: str) -> bool:
    lines = [line for line in str(text or "").splitlines() if line.strip()]
    if len(lines) < 2:
        return False
    return all("\t" in line for line in lines[:2])


def _lookup_option_path(options: dict[str, Any], path: str) -> Any:
    current: Any = options
    for segment in path.split("."):
        if not isinstance(current, dict) or segment not in current:
            return None
        current = current[segment]
    return current


def _merge_nested_options(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_nested_options(dict(merged[key]), value)
            continue
        merged[key] = value
    return merged


def _request_option_overrides_from_args(args: argparse.Namespace) -> dict[str, Any]:
    overrides: dict[str, Any] = {"source": "regression-baseline"}
    post_process_options: dict[str, Any] = {}
    if getattr(args, "enable_layout_reading_order", None) is not None:
        post_process_options["layout_reading_order"] = bool(args.enable_layout_reading_order)
    table_options: dict[str, Any] = {}
    if getattr(args, "enable_table_structure", None) is not None:
        table_options["enabled"] = bool(args.enable_table_structure)
    if getattr(args, "table_output_format", None) is not None:
        table_options["output_format"] = str(args.table_output_format)
    if getattr(args, "table_header_rows", None) is not None:
        table_options["header_rows"] = max(1, int(args.table_header_rows))
    if post_process_options:
        overrides["post_process"] = post_process_options
    if table_options:
        overrides["enrichment"] = {"table_structure": table_options}
    return overrides


def _layout_reading_order_quality_to_dict(
    *,
    blocks: Sequence[Any],
    request_options: dict[str, Any],
) -> dict[str, Any]:
    multi_column_pages: set[int] = set()
    applied_pages: set[int] = set()
    applied_blocks = 0
    metadata_present = False
    strategy_counts: dict[str, int] = {}

    for block in blocks:
        metadata = getattr(block, "metadata", {}) or {}
        if not isinstance(metadata, dict):
            continue
        page_number = _safe_int(metadata.get("page"))
        if _safe_int(metadata.get("column_count_hint")) and int(metadata.get("column_count_hint", 1)) > 1 and page_number is not None:
            multi_column_pages.add(page_number)
        if "layout_reading_order_applied" in metadata:
            metadata_present = True
        if not metadata.get("layout_reading_order_applied"):
            continue
        applied_blocks += 1
        if page_number is not None:
            applied_pages.add(page_number)
        strategy = str(metadata.get("layout_reading_order_strategy") or "unknown")
        strategy_counts[strategy] = strategy_counts.get(strategy, 0) + 1

    enabled_override = _lookup_option_path(request_options, "post_process.layout_reading_order")
    if enabled_override is None:
        enabled_override = _lookup_option_path(request_options, "enrichment.layout_reading_order.enabled")
    enabled = bool(enabled_override) if enabled_override is not None else metadata_present
    applied_page_ratio = (
        round(len(applied_pages) / len(multi_column_pages), 4)
        if multi_column_pages
        else 0.0
    )
    return {
        "enabled": enabled,
        "multi_column_pages": len(multi_column_pages),
        "applied_pages": len(applied_pages),
        "applied_blocks": applied_blocks,
        "applied_page_ratio": applied_page_ratio,
        "strategy_counts": strategy_counts,
    }


def _layout_quality_for_check(payload: dict[str, Any]) -> dict[str, Any]:
    existing = payload.get("layout_quality")
    if isinstance(existing, dict) and existing:
        return existing
    layout_signals = payload.get("layout_signals") or {}
    multi_column_pages = int(layout_signals.get("multi_column_pages", 0) or 0)
    enabled = multi_column_pages > 0
    applied_pages = multi_column_pages if enabled else 0
    applied_page_ratio = 1.0 if enabled and multi_column_pages > 0 else 0.0
    return {
        "enabled": enabled,
        "multi_column_pages": multi_column_pages,
        "applied_pages": applied_pages,
        "applied_blocks": 0,
        "applied_page_ratio": applied_page_ratio,
        "strategy_counts": {},
    }


def _structure_quality_for_check(payload: dict[str, Any]) -> dict[str, Any]:
    existing = payload.get("structure_quality")
    if isinstance(existing, dict) and existing:
        result = dict(existing)
        result["enabled"] = True
        return result
    return {
        "enabled": False,
        "directory_recognition_rate": 0.0,
        "toc_recognition_rate": 0.0,
        "chapter_coverage_rate": 0.0,
        "noise_ratio": 0.0,
        "heading_body_binding_rate": 0.0,
        "evidence_binding_strength": 0.0,
        "structure_usability_score": 0.0,
    }


def _table_quality_to_dict(
    *,
    blocks: Sequence[Any],
    chunks: Sequence[Any],
    request_options: dict[str, Any],
) -> dict[str, Any]:
    table_blocks = [
        block
        for block in blocks
        if getattr(getattr(block, "type", None), "value", getattr(block, "type", None)) == "table"
    ]
    table_chunks = [
        chunk
        for chunk in chunks
        if str(getattr(chunk, "semantic_role", "")).strip().lower() == "table"
    ]

    table_blocks_with_cells = 0
    total_rows = 0
    total_cols = 0
    for block in table_blocks:
        cells = _normalize_table_cells(getattr(block, "metadata", {}).get("cells"))
        if not cells:
            continue
        table_blocks_with_cells += 1
        total_rows += len(cells)
        total_cols += max((len(row) for row in cells), default=0)

    output_format = str(
        _lookup_option_path(request_options, "enrichment.table_structure.output_format") or "markdown"
    ).lower()
    enabled = bool(_lookup_option_path(request_options, "enrichment.table_structure.enabled"))
    rendered_ready_chunks = 0
    markdown_ready_chunks = 0
    tsv_ready_chunks = 0
    for chunk in table_chunks:
        text = str(getattr(chunk, "text", "") or "")
        markdown_ready = _looks_like_markdown_table(text)
        tsv_ready = _looks_like_tsv_table(text)
        if markdown_ready:
            markdown_ready_chunks += 1
        if tsv_ready:
            tsv_ready_chunks += 1
        if output_format == "tsv":
            rendered_ready_chunks += int(tsv_ready)
        else:
            rendered_ready_chunks += int(markdown_ready)

    table_chunk_count = len(table_chunks)
    rendered_ready_ratio = (
        round(rendered_ready_chunks / table_chunk_count, 4)
        if table_chunk_count > 0
        else 0.0
    )
    return {
        "enabled": enabled,
        "output_format": output_format,
        "table_block_count": len(table_blocks),
        "table_blocks_with_cells": table_blocks_with_cells,
        "table_chunk_count": table_chunk_count,
        "rendered_ready_chunks": rendered_ready_chunks,
        "rendered_ready_ratio": rendered_ready_ratio,
        "markdown_ready_chunks": markdown_ready_chunks,
        "tsv_ready_chunks": tsv_ready_chunks,
        "total_rows": total_rows,
        "total_cols": total_cols,
        "mean_rows_per_table": round(total_rows / table_blocks_with_cells, 3) if table_blocks_with_cells else 0.0,
        "mean_cols_per_table": round(total_cols / table_blocks_with_cells, 3) if table_blocks_with_cells else 0.0,
    }


def _apply_runtime_overrides(runtime: Any, args: argparse.Namespace) -> None:
    strip_mode = args.strip_headers_footers
    if strip_mode == "default":
        return
    target = strip_mode == "on"
    for parser in getattr(runtime, "parsers", ()):
        if getattr(parser, "name", None) != "pdf-text":
            continue
        if hasattr(parser, "_strip_hf_enabled"):
            parser._strip_hf_enabled = target


def _run_one(
    runtime,
    *,
    fixture: Path,
    top_pages: int,
    request_options: dict[str, Any],
    fixture_root: Path | None = None,
) -> dict[str, Any]:
    media_type = _detect_media_type(fixture)
    started = time.monotonic()
    doc_id = f"regression:{fixture.name}"
    tenant_id = str(request_options.get("tenant_id") or "default")
    try:
        heartbeat_interval = float(os.environ.get("PARSECORE_REGRESSION_HEARTBEAT_S", "30") or 30)
    except ValueError:
        heartbeat_interval = 30.0
    stop_heartbeat = threading.Event()

    def _emit_heartbeat() -> None:
        while heartbeat_interval > 0 and not stop_heartbeat.wait(heartbeat_interval):
            elapsed = time.monotonic() - started
            print(
                f"[heartbeat] {fixture.name}: {elapsed:.1f}s elapsed (still parsing)",
                flush=True,
            )

    print(f"[run] {fixture.name}: parsing started", flush=True)
    heartbeat_thread: threading.Thread | None = None
    if heartbeat_interval > 0:
        heartbeat_thread = threading.Thread(
            target=_emit_heartbeat,
            name=f"regression-heartbeat-{fixture.name}",
            daemon=True,
        )
        heartbeat_thread.start()
    try:
        outcome = runtime.submit(
            ParseRequest(
                doc_id=doc_id,
                file_path=str(fixture),
                media_type=media_type,
                options=request_options,
            )
        )
    finally:
        stop_heartbeat.set()
        if heartbeat_thread is not None:
            heartbeat_thread.join(timeout=1.0)
    elapsed_s = round(time.monotonic() - started, 3)
    print(f"[run] {fixture.name}: parsing finished in {elapsed_s:.1f}s", flush=True)
    quality = evaluate_blocks(
        outcome.blocks,
        source_pdf_page_count=_source_pdf_page_count(fixture),
    )
    layout_signals = evaluate_layout_signals(outcome.blocks)
    embedding_quality = evaluate_chunk_embeddings(outcome.chunks)
    # A warning run can be sealed while the formal reader still serves OLD.
    # Measure the run produced by this submit, never OLD or an empty live tier.
    snapshot = runtime.get_document(doc_id=doc_id, tenant_id=tenant_id)
    if runtime.run_publication_ready:
        runs = runtime.run_store.list_runs(doc_id=doc_id, tenant_id=tenant_id)
        record = next((run for run in runs if run.job_id == outcome.job.job_id), None)
        if record is None:
            raise RuntimeError("Regression outcome has no matching run")
        if snapshot.get("publication", {}).get("served_run_id") != record.parse_run_id:
            snapshot = runtime.get_document_preview(
                doc_id=doc_id,
                tenant_id=tenant_id,
                parse_run_id=record.parse_run_id,
            )
        if snapshot.get("publication", {}).get("served_run_id") != record.parse_run_id:
            raise RuntimeError("Regression snapshot does not match the measured run")
    index_manifest = snapshot.get("index_manifest") or {}
    structure_quality = dict(index_manifest.get("structure_quality") or {})
    manual_anatomy = dict(index_manifest.get("manual_anatomy") or {})

    table_blocks = sum(1 for b in outcome.blocks if getattr(b.type, "value", b.type) == "table")
    paragraph_blocks = sum(
        1 for b in outcome.blocks if getattr(b.type, "value", b.type) == "paragraph"
    )

    return {
        **_fixture_record(fixture, fixture_root),
        "elapsed_s": elapsed_s,
        "request_options": request_options,
        "block_counts": {
            "total": len(outcome.blocks),
            "paragraph": paragraph_blocks,
            "table": table_blocks,
            "chunks": len(outcome.chunks),
        },
        "quality": _report_to_dict(quality, top_pages=top_pages),
        "layout_signals": _layout_signals_to_dict(layout_signals, top_pages=top_pages),
        "layout_quality": _layout_reading_order_quality_to_dict(
            blocks=outcome.blocks,
            request_options=request_options,
        ),
        "embedding_quality": _embedding_quality_to_dict(embedding_quality),
        "table_quality": _table_quality_to_dict(
            blocks=outcome.blocks,
            chunks=outcome.chunks,
            request_options=request_options,
        ),
        "structure_quality": structure_quality,
        "manual_anatomy": manual_anatomy,
    }


def _run_all(*, config: Path, fixtures: list[Path], top_pages: int) -> dict[str, Any]:
    runtime = build_runtime(config)
    _apply_runtime_overrides(runtime, argparse.Namespace(strip_headers_footers="default"))
    results = [
        _run_one(
            runtime,
            fixture=fx,
            top_pages=top_pages,
            request_options={"source": "regression-baseline"},
        )
        for fx in fixtures
    ]
    return {
        "config": str(config),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "fixtures": results,
    }


def _current_git_revision() -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            check=False,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    revision = result.stdout.strip()
    return revision or None


def _current_source_tree_state() -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(ROOT), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True,
            check=False,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    if result.returncode != 0:
        return "unknown"
    return "dirty" if result.stdout.strip() else "clean"


def _baseline_version_metadata(
    args: argparse.Namespace,
    *,
    output_path: Path,
    source_commit: str | None,
    source_tree_state: str,
) -> dict[str, Any]:
    evidence_id = str(getattr(args, "source_evidence_id", "") or "").strip()
    evidence_sha256 = str(getattr(args, "source_evidence_sha256", "") or "").strip().lower()
    evidence_provenance = str(getattr(args, "source_evidence_provenance", "") or "").strip()
    if bool(evidence_id) != bool(evidence_sha256):
        raise ValueError("--source-evidence-id and --source-evidence-sha256 must be supplied together")
    if evidence_sha256 and re.fullmatch(r"[0-9a-f]{64}", evidence_sha256) is None:
        raise ValueError("--source-evidence-sha256 must be a 64-character SHA-256 digest")
    allowed_provenance = {
        "exact_commit_run",
        "count_aligned_recorded_measurement",
        "opaque_historical_digest",
    }
    if evidence_id and evidence_provenance not in allowed_provenance:
        raise ValueError("source evidence requires a supported --source-evidence-provenance")
    if not evidence_id and evidence_provenance:
        raise ValueError("--source-evidence-provenance requires source evidence id and digest")
    revision = str(getattr(args, "baseline_revision", "") or output_path.stem).strip()
    if not revision:
        raise ValueError("baseline revision cannot be blank")
    if source_commit and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", source_commit) is None:
        raise ValueError("source_commit must be a full Git object id when available")
    if source_tree_state not in {"clean", "dirty", "unknown"}:
        raise ValueError("source tree state must be clean, dirty, or unknown")
    if evidence_provenance == "exact_commit_run" and (
        not source_commit or source_tree_state != "clean"
    ):
        raise ValueError("exact_commit_run requires a known commit and clean tracked source tree")
    return {
        "schema_version": 2,
        "baseline_revision": revision,
        "source_commit": source_commit,
        "source_tree_state": source_tree_state,
        "source_evidence": (
            {"id": evidence_id, "sha256": evidence_sha256, "provenance": evidence_provenance}
            if evidence_id
            else None
        ),
    }


def _cmd_save(args: argparse.Namespace) -> int:
    out = Path(args.out)
    try:
        version_metadata = _baseline_version_metadata(
            args,
            output_path=out,
            source_commit=_current_git_revision(),
            source_tree_state=_current_source_tree_state(),
        )
    except ValueError as exc:
        print(f"[save] invalid baseline metadata: {exc}")
        return 2
    runtime = build_runtime(Path(args.config))
    _apply_runtime_overrides(runtime, args)
    request_option_overrides = _request_option_overrides_from_args(args)
    fixture_root = _resolve_fixture_root(getattr(args, "fixture_root", None))
    payload = {
        **version_metadata,
        "config": str(Path(args.config)),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "post_process_overrides": {"strip_headers_footers": args.strip_headers_footers},
        "request_option_overrides": request_option_overrides,
        "fixture_root_env": FIXTURE_ROOT_ENV if fixture_root is not None else None,
        "fixtures": [
            _run_one(
                runtime,
                fixture=Path(p),
                top_pages=args.top_pages,
                request_options=request_option_overrides,
                fixture_root=fixture_root,
            )
            for p in args.pdf
        ],
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    for fixture in payload["fixtures"]:
        q = fixture["quality"]
        layout = fixture["layout_signals"]
        structure = _structure_quality_for_check(fixture)
        print(
            f"[save] {fixture['fixture_name']}"
            f" blocks={fixture['block_counts']['total']}"
            f" pages={q['page_count']}"
            f" source_pdf_pages={q.get('source_pdf_page_count')}"
            f" block_home_pages={q.get('block_home_page_count', q['page_count'])}"
            f" span_pages={q.get('span_covered_page_count', q['page_count'])}"
            f" content_pages={q.get('content_evidence_page_count', 0)}"
            f" missing_source_pages={len(q.get('uncovered_source_page_numbers', []))}"
            f" very_short_ratio={q['very_short_ratio']:.4f}"
            f" layout_pages={layout['pages_with_layout_metadata']}"
            f" multi_col={layout['multi_column_pages']}"
            f" stripped_pages={layout['header_footer_stripped_pages']}"
            f" ocr_attempted={layout.get('ocr_attempted_pages', 0)}"
            f" ocr_pages={layout.get('ocr_fallback_pages', 0)}"
            f" ocr_failed={layout.get('ocr_failed_pages', 0)}"
            f" layout_ro_pages={fixture['layout_quality']['applied_pages']}"
            f" embedded_ratio={fixture['embedding_quality']['embedded_chunk_ratio']:.4f}"
            f" table_ready={fixture['table_quality']['rendered_ready_ratio']:.4f}"
            f" table_cells={fixture['table_quality']['table_blocks_with_cells']}"
            f" toc_recog={structure.get('toc_recognition_rate', structure.get('directory_recognition_rate', 0.0)):.4f}"
            f" chapter_cov={structure.get('chapter_coverage_rate', 0.0):.4f}"
            f" noise_ratio={structure.get('noise_ratio', 0.0):.4f}"
            f" heading_bind={structure.get('heading_body_binding_rate', 0.0):.4f}"
            f" evidence_bind={structure.get('evidence_binding_strength', 0.0):.4f}"
            f" elapsed={fixture['elapsed_s']}s"
        )
    print(f"[save] wrote {out}")
    return 0


def _drift_breakdown(baseline, candidate):
    """Separate block composition from page coverage without changing budgets."""
    old, new = baseline["block_counts"], candidate["block_counts"]
    delta = {key: new[key] - old[key] for key in ("total", "paragraph", "table")
             if key in old and key in new}
    if len(delta) == 3:
        delta["other"] = delta["total"] - delta["paragraph"] - delta["table"]
    quality = candidate["quality"]
    return {
        "block_deltas": delta,
        "content_blocks": quality.get("total_blocks"),
        "start_pages": quality.get("page_count"),
        "physical_pages": quality.get("source_pdf_page_count"),
        "span_pages": quality.get("span_covered_page_count"),
        "content_pages": quality.get("content_evidence_page_count"),
        "missing_content_pages": quality.get("pages_without_content_evidence"),
        "comparable_physical_counts": bool(
            baseline["quality"].get("source_pdf_page_count") and quality.get("source_pdf_page_count")
        ),
    }


def _check_drift(
    *,
    name: str,
    baseline: dict[str, Any],
    candidate: dict[str, Any],
    args: argparse.Namespace,
) -> list[str]:
    failures: list[str] = []
    bq = baseline["quality"]
    cq = candidate["quality"]
    be = baseline.get("embedding_quality") or {}
    ce = candidate.get("embedding_quality") or {}

    # A stable number of block starts can hide a lost continuation page.
    # Compare physical sources separately and keep the legacy start-page gate.
    if bq.get("source_pdf_page_count"):
        if cq.get("source_pdf_page_count") != bq["source_pdf_page_count"]:
            failures.append(f"{name}: source_pdf_page_count changed or unavailable")
        for key in ("uncovered_source_page_numbers", "pages_without_content_evidence",
                    "span_only_page_numbers"):
            if key not in bq:
                continue
            if not isinstance(cq.get(key), list):
                failures.append(f"{name}: {key} unavailable")
                continue
            lost = set(cq[key]) - set(bq[key])
            if lost:
                failures.append(f"{name}: {key} increased on {len(lost)} page(s)")

    # Absolute deltas.
    for key, budget_attr in (
        ("very_short_ratio", "max_very_short_delta"),
        ("page_count", "max_page_count_delta"),
        ("numeric_heavy_total", "max_numeric_heavy_delta"),
        ("suspected_header_footer_total", "max_header_footer_delta"),
    ):
        budget = getattr(args, budget_attr)
        delta = cq[key] - bq[key]
        # Drift in either direction counts; numeric_heavy / header_footer are
        # informational, so we only fail on increases (worse noise).
        if key in ("numeric_heavy_total", "suspected_header_footer_total"):
            if delta > budget:
                failures.append(
                    f"{name}: {key} grew by {delta} (budget +{budget})"
                )
        elif key == "very_short_ratio":
            if abs(delta) > budget:
                failures.append(
                    f"{name}: {key} drifted by {delta:+.4f} (budget ±{budget})"
                )
        else:  # page_count
            if abs(delta) > budget:
                failures.append(
                    f"{name}: {key} drifted by {delta:+d} (budget ±{budget})"
                )

    # Relative drift on total_blocks.
    base_blocks = max(1, baseline["block_counts"]["total"])
    delta_pct = (candidate["block_counts"]["total"] - base_blocks) / base_blocks
    if abs(delta_pct) > args.max_block_count_delta_pct:
        failures.append(
            f"{name}: total_blocks drifted by {delta_pct:+.2%}"
            f" (budget ±{args.max_block_count_delta_pct:.2%})"
        )

    embedded_ratio_drop = float(be.get("embedded_chunk_ratio", 0.0)) - float(
        ce.get("embedded_chunk_ratio", 0.0)
    )
    if embedded_ratio_drop > args.max_embedded_chunk_ratio_drop:
        failures.append(
            f"{name}: embedded_chunk_ratio dropped by {embedded_ratio_drop:.4f}"
            f" (budget +{args.max_embedded_chunk_ratio_drop:.4f})"
        )

    bl = _layout_quality_for_check(baseline)
    cl = _layout_quality_for_check(candidate)
    if bl.get("enabled") or cl.get("enabled"):
        applied_pages_drop = int(bl.get("applied_pages", 0)) - int(cl.get("applied_pages", 0))
        if applied_pages_drop > args.max_layout_reading_order_pages_drop:
            failures.append(
                f"{name}: layout_reading_order applied_pages dropped by {applied_pages_drop}"
                f" (budget +{args.max_layout_reading_order_pages_drop})"
            )
        applied_ratio_drop = float(bl.get("applied_page_ratio", 0.0)) - float(
            cl.get("applied_page_ratio", 0.0)
        )
        if applied_ratio_drop > args.max_layout_reading_order_page_ratio_drop:
            failures.append(
                f"{name}: layout_reading_order applied_page_ratio dropped by {applied_ratio_drop:.4f}"
                f" (budget +{args.max_layout_reading_order_page_ratio_drop:.4f})"
            )

    bt = baseline.get("table_quality") or {}
    ct = candidate.get("table_quality") or {}
    if bt.get("enabled") or ct.get("enabled"):
        rendered_ratio_drop = float(bt.get("rendered_ready_ratio", 0.0)) - float(
            ct.get("rendered_ready_ratio", 0.0)
        )
        if rendered_ratio_drop > args.max_table_rendered_ready_ratio_drop:
            failures.append(
                f"{name}: table rendered_ready_ratio dropped by {rendered_ratio_drop:.4f}"
                f" (budget +{args.max_table_rendered_ready_ratio_drop:.4f})"
            )
        cells_drop = int(bt.get("table_blocks_with_cells", 0)) - int(
            ct.get("table_blocks_with_cells", 0)
        )
        if cells_drop > args.max_table_blocks_with_cells_drop:
            failures.append(
                f"{name}: table_blocks_with_cells dropped by {cells_drop}"
                f" (budget +{args.max_table_blocks_with_cells_drop})"
            )

    bs = _structure_quality_for_check(baseline)
    cs = _structure_quality_for_check(candidate)
    if bs.get("enabled") or cs.get("enabled"):
        for key, budget_attr in (
            ("directory_recognition_rate", "max_directory_recognition_drop"),
            ("chapter_coverage_rate", "max_chapter_coverage_drop"),
            ("heading_body_binding_rate", "max_heading_body_binding_drop"),
            ("evidence_binding_strength", "max_evidence_binding_strength_drop"),
        ):
            budget = float(getattr(args, budget_attr, 0.05))
            delta = float(bs.get(key, 0.0)) - float(cs.get(key, 0.0))
            if delta > budget:
                failures.append(
                    f"{name}: {key} dropped by {delta:.4f}"
                    f" (budget +{budget:.4f})"
                )
        noise_increase_budget = float(getattr(args, "max_noise_ratio_increase", 0.05))
        noise_delta = float(cs.get("noise_ratio", 0.0)) - float(bs.get("noise_ratio", 0.0))
        if noise_delta > noise_increase_budget:
            failures.append(
                f"{name}: noise_ratio increased by {noise_delta:.4f}"
                f" (budget +{noise_increase_budget:.4f})"
            )
    return failures


def _cmd_check(args: argparse.Namespace) -> int:
    baseline_path = Path(args.baseline)
    baseline_payload = json.loads(baseline_path.read_text(encoding="utf-8"))
    baseline_index = {fx["fixture_name"]: fx for fx in baseline_payload["fixtures"]}
    baseline_fixture_root_env = str(
        baseline_payload.get("fixture_root_env") or FIXTURE_ROOT_ENV
    ).strip() or FIXTURE_ROOT_ENV
    fixture_root = _resolve_fixture_root(
        getattr(args, "fixture_root", None),
        env_name=baseline_fixture_root_env,
    )

    fixtures = [Path(p) for p in args.pdf] or [
        _resolve_fixture_entry_path(
            fx,
            baseline_dir=baseline_path.parent,
            fixture_root=fixture_root,
            fixture_root_env=baseline_fixture_root_env,
        )
        for fx in baseline_payload["fixtures"]
    ]
    runtime = build_runtime(Path(args.config))
    baseline_override = str(
        (baseline_payload.get("post_process_overrides") or {}).get(
            "strip_headers_footers", "default"
        )
    )
    baseline_request_overrides = dict(
        baseline_payload.get("request_option_overrides") or {"source": "regression-baseline"}
    )
    requested_override = args.strip_headers_footers
    if requested_override == "default":
        requested_override = baseline_override
    requested_request_overrides = _request_option_overrides_from_args(args)
    effective_request_overrides = _merge_nested_options(
        baseline_request_overrides,
        requested_request_overrides,
    )
    _apply_runtime_overrides(
        runtime,
        argparse.Namespace(strip_headers_footers=requested_override),
    )

    failures: list[str] = []
    for fixture in fixtures:
        candidate = _run_one(
            runtime,
            fixture=fixture,
            top_pages=args.top_pages,
            request_options=effective_request_overrides,
        )
        base = baseline_index.get(fixture.name)
        if base is None:
            print(f"[check] {fixture.name}: no baseline entry, skipped")
            continue
        cq = candidate["quality"]
        bq = base["quality"]
        candidate_layout = candidate.get("layout_signals", {})
        baseline_layout = base.get("layout_signals", {})
        candidate_layout_quality = _layout_quality_for_check(candidate)
        baseline_layout_quality = _layout_quality_for_check(base)
        candidate_embedding = candidate.get("embedding_quality", {})
        baseline_embedding = base.get("embedding_quality", {})
        candidate_table = candidate.get("table_quality", {})
        baseline_table = base.get("table_quality", {})
        candidate_structure = _structure_quality_for_check(candidate)
        baseline_structure = _structure_quality_for_check(base)
        print(
            f"[check] {fixture.name}"
            f" blocks={candidate['block_counts']['total']} (baseline {base['block_counts']['total']})"
            f" pages={cq['page_count']} (baseline {bq['page_count']})"
            f" source_pdf_pages={cq.get('source_pdf_page_count')}"
            f" block_home_pages={cq.get('block_home_page_count', cq['page_count'])}"
            f" span_pages={cq.get('span_covered_page_count', cq['page_count'])}"
            f" content_pages={cq.get('content_evidence_page_count', 0)}"
            f" missing_source_pages={len(cq.get('uncovered_source_page_numbers', []))}"
            f" very_short_ratio={cq['very_short_ratio']:.4f} (baseline {bq['very_short_ratio']:.4f})"
            f" layout_pages={candidate_layout.get('pages_with_layout_metadata', 0)}"
            f" (baseline {baseline_layout.get('pages_with_layout_metadata', 0)})"
            f" multi_col={candidate_layout.get('multi_column_pages', 0)}"
            f" (baseline {baseline_layout.get('multi_column_pages', 0)})"
            f" layout_ro_pages={candidate_layout_quality.get('applied_pages', 0)}"
            f" (baseline {baseline_layout_quality.get('applied_pages', 0)})"
            f" stripped_pages={candidate_layout.get('header_footer_stripped_pages', 0)}"
            f" (baseline {baseline_layout.get('header_footer_stripped_pages', 0)})"
            f" ocr_pages={candidate_layout.get('ocr_fallback_pages', 0)}"
            f" (baseline {baseline_layout.get('ocr_fallback_pages', 0)})"
            f" embedded_ratio={candidate_embedding.get('embedded_chunk_ratio', 0.0):.4f}"
            f" (baseline {baseline_embedding.get('embedded_chunk_ratio', 0.0):.4f})"
            f" table_ready={candidate_table.get('rendered_ready_ratio', 0.0):.4f}"
            f" (baseline {baseline_table.get('rendered_ready_ratio', 0.0):.4f})"
            f" table_cells={candidate_table.get('table_blocks_with_cells', 0)}"
            f" (baseline {baseline_table.get('table_blocks_with_cells', 0)})"
            f" toc_recog={candidate_structure.get('toc_recognition_rate', candidate_structure.get('directory_recognition_rate', 0.0)):.4f}"
            f" (baseline {baseline_structure.get('toc_recognition_rate', baseline_structure.get('directory_recognition_rate', 0.0)):.4f})"
            f" chapter_cov={candidate_structure.get('chapter_coverage_rate', 0.0):.4f}"
            f" (baseline {baseline_structure.get('chapter_coverage_rate', 0.0):.4f})"
            f" noise_ratio={candidate_structure.get('noise_ratio', 0.0):.4f}"
            f" (baseline {baseline_structure.get('noise_ratio', 0.0):.4f})"
            f" heading_bind={candidate_structure.get('heading_body_binding_rate', 0.0):.4f}"
            f" (baseline {baseline_structure.get('heading_body_binding_rate', 0.0):.4f})"
            f" evidence_bind={candidate_structure.get('evidence_binding_strength', 0.0):.4f}"
            f" (baseline {baseline_structure.get('evidence_binding_strength', 0.0):.4f})"
        )
        if (
            candidate_layout.get("ocr_attempted_pages", 0)
            or baseline_layout.get("ocr_attempted_pages", 0)
            or candidate_layout.get("ocr_total_elapsed_s", 0.0)
            or baseline_layout.get("ocr_total_elapsed_s", 0.0)
        ):
            print(
                f"[check][ocr] {fixture.name}"
                f" layout_s={candidate_layout.get('layout_elapsed_s', 0.0):.3f}"
                f" (baseline {baseline_layout.get('layout_elapsed_s', 0.0):.3f})"
                f" ocr_total_s={candidate_layout.get('ocr_total_elapsed_s', 0.0):.3f}"
                f" (baseline {baseline_layout.get('ocr_total_elapsed_s', 0.0):.3f})"
                f" render_s={candidate_layout.get('ocr_render_elapsed_s', 0.0):.3f}"
                f" (baseline {baseline_layout.get('ocr_render_elapsed_s', 0.0):.3f})"
                f" prep_s={candidate_layout.get('ocr_input_prepare_elapsed_s', 0.0):.3f}"
                f" (baseline {baseline_layout.get('ocr_input_prepare_elapsed_s', 0.0):.3f})"
                f" engine_s={candidate_layout.get('ocr_engine_exec_elapsed_s', 0.0):.3f}"
                f" (baseline {baseline_layout.get('ocr_engine_exec_elapsed_s', 0.0):.3f})"
                f" call_s={candidate_layout.get('ocr_call_elapsed_s', 0.0):.3f}"
                f" (baseline {baseline_layout.get('ocr_call_elapsed_s', 0.0):.3f})"
                f" provider_s={candidate_layout.get('ocr_provider_elapsed_s', 0.0):.3f}"
                f" (baseline {baseline_layout.get('ocr_provider_elapsed_s', 0.0):.3f})"
                f" det_s={candidate_layout.get('ocr_provider_det_elapsed_s', 0.0):.3f}"
                f" (baseline {baseline_layout.get('ocr_provider_det_elapsed_s', 0.0):.3f})"
                f" cls_s={candidate_layout.get('ocr_provider_cls_elapsed_s', 0.0):.3f}"
                f" (baseline {baseline_layout.get('ocr_provider_cls_elapsed_s', 0.0):.3f})"
                f" rec_s={candidate_layout.get('ocr_provider_rec_elapsed_s', 0.0):.3f}"
                f" (baseline {baseline_layout.get('ocr_provider_rec_elapsed_s', 0.0):.3f})"
                f" crops={int(candidate_layout.get('ocr_provider_crop_count', 0))}"
                f" (baseline {int(baseline_layout.get('ocr_provider_crop_count', 0))})"
                f" cls_180={int(candidate_layout.get('ocr_provider_cls_rotate_positive_count', 0))}"
                f" (baseline {int(baseline_layout.get('ocr_provider_cls_rotate_positive_count', 0))})"
                f" cls_180_hi={int(candidate_layout.get('ocr_provider_cls_rotate_high_count', 0))}"
                f" (baseline {int(baseline_layout.get('ocr_provider_cls_rotate_high_count', 0))})"
                f" post_s={candidate_layout.get('ocr_postprocess_elapsed_s', 0.0):.3f}"
                f" (baseline {baseline_layout.get('ocr_postprocess_elapsed_s', 0.0):.3f})"
                f" max_page_ocr_s={candidate_layout.get('max_ocr_page_elapsed_s', 0.0):.3f}"
                f" (baseline {baseline_layout.get('max_ocr_page_elapsed_s', 0.0):.3f})"
            )
            hot_pages = list(candidate_layout.get("ocr_hot_pages") or [])[: min(args.top_pages, 5)]
            if hot_pages:
                print(
                    f"[check][ocr-hot-pages] {fixture.name} "
                    + "; ".join(_format_ocr_page_signal(page) for page in hot_pages)
                )
            sparse_pages = list(candidate_layout.get("ocr_sparse_cls_pages") or [])[: min(args.top_pages, 5)]
            if sparse_pages:
                print(
                    f"[check][ocr-sparse-cls] {fixture.name} "
                    + "; ".join(_format_ocr_page_signal(page) for page in sparse_pages)
                )
        differences = _check_drift(name=fixture.name, baseline=base, candidate=candidate, args=args)
        if differences:
            print("[check][drift] " + json.dumps(_drift_breakdown(base, candidate), sort_keys=True))
            failures.extend(differences)

    if failures:
        print("[check] REGRESSION DETECTED:")
        for line in failures:
            print(f"  - {line}")
        return 1
    print("[check] OK: all metrics within budget")
    return 0


def _cmd_check_suite(args: argparse.Namespace) -> int:
    suite_path = Path(args.suite)
    include_tags = tuple(str(tag).strip() for tag in (args.include_tags or []) if str(tag).strip())
    report = corpus_manifest.validate_suite(
        suite_path,
        fixture_root=getattr(args, "fixture_root", None),
        include_tags=include_tags,
    )
    totals = report.totals
    print(
        f"[suite][corpus] status={report.status}"
        f" available={str(report.available).lower()}"
        f" verified={str(report.verified).lower()}"
        f" entries={totals['entries']}"
        f" selected={totals['selected_entries']}"
        f" verified_entries={totals['verified_entries']}"
        f" missing={totals['missing_entries']}"
        f" unavailable={totals['unavailable_entries']}"
        f" empty={totals['empty_entries']}"
        f" hash_drift={totals['hash_drift_entries']}"
        f" error={totals['error_entries']}"
        f" disabled={totals['disabled_entries']}"
        f" skipped={totals['skipped_entries']}"
        + (f" reason={report.reason}" if report.reason else "")
    )
    if totals["entries"] == 0:
        print(f"[suite] no entries in {suite_path}")
        return 1

    failures: list[str] = []
    unverified: list[str] = []
    checked = 0
    for entry in report.entries:
        if entry.disabled:
            print(f"[suite][corpus] DISABLED: {entry.name}: {entry.reason}")
            continue
        if entry.skipped:
            excluded = [tag for tag in entry.tags if tag in corpus_manifest.DEFAULT_EXCLUDED_TAGS]
            print(f"[suite] SKIP ({', '.join(excluded) or 'tag'}): {entry.name}")
            continue
        label = entry.name
        if entry.status not in corpus_manifest.RUNNABLE_STATUSES:
            unverified.append(f"{label}: {entry.reason}")
            print(f"[suite][corpus] UNVERIFIED: {label}: {entry.reason} - {entry.message}")
            continue
        if entry.status == corpus_manifest.STATUS_HASH_DRIFT:
            unverified.append(f"{label}: {entry.reason}")
            print(f"[suite][corpus] HASH DRIFT: {label}: {entry.message}")
        baseline_path = Path(entry.baseline_path or "")
        print(f"[suite] {label}: {baseline_path}")
        check_args = argparse.Namespace(
            config=args.config,
            fixture_root=args.fixture_root,
            top_pages=args.top_pages,
            strip_headers_footers=args.strip_headers_footers,
            enable_layout_reading_order=args.enable_layout_reading_order,
            enable_table_structure=args.enable_table_structure,
            table_output_format=args.table_output_format,
            table_header_rows=args.table_header_rows,
            pdf=[],
            baseline=str(baseline_path),
            max_very_short_delta=args.max_very_short_delta,
            max_block_count_delta_pct=args.max_block_count_delta_pct,
            max_page_count_delta=args.max_page_count_delta,
            max_numeric_heavy_delta=args.max_numeric_heavy_delta,
            max_header_footer_delta=args.max_header_footer_delta,
            max_embedded_chunk_ratio_drop=args.max_embedded_chunk_ratio_drop,
            max_layout_reading_order_pages_drop=args.max_layout_reading_order_pages_drop,
            max_layout_reading_order_page_ratio_drop=args.max_layout_reading_order_page_ratio_drop,
            max_table_rendered_ready_ratio_drop=args.max_table_rendered_ready_ratio_drop,
            max_table_blocks_with_cells_drop=args.max_table_blocks_with_cells_drop,
            max_directory_recognition_drop=args.max_directory_recognition_drop,
            max_chapter_coverage_drop=args.max_chapter_coverage_drop,
            max_noise_ratio_increase=args.max_noise_ratio_increase,
            max_heading_body_binding_drop=args.max_heading_body_binding_drop,
            max_evidence_binding_strength_drop=args.max_evidence_binding_strength_drop,
        )
        if _cmd_check(check_args) != 0:
            failures.append(label)
        else:
            checked += 1

    if unverified:
        print(
            f"[suite][corpus] CORPUS NOT VERIFIED: {report.reason}: {report.message}"
            f" | unverified entries: {', '.join(unverified)}"
        )
        if getattr(args, "require_verified_corpus", False):
            failures.append(f"corpus-not-verified ({len(unverified)} entry/entries)")
    if failures:
        print(f"[suite] FAILED: {', '.join(failures)}")
        return 1
    if unverified:
        print(
            f"[suite] OK: {checked} baseline(s) passed; corpus NOT verified ({report.reason})"
            " - rerun with --require-verified-corpus to fail instead"
        )
        return 0
    print("[suite] OK: all baselines passed")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ParseCore regression baseline runner")
    parser.add_argument(
        "--config",
        default=str(ROOT / "parsecore.toml"),
        help="ParseCore config file (default: %(default)s)",
    )
    parser.add_argument(
        "--fixture-root",
        default=None,
        help=f"Portable regression fixture root (defaults to env {FIXTURE_ROOT_ENV})",
    )
    parser.add_argument("--top-pages", type=int, default=10, help="Top-N noisy pages to record")
    parser.add_argument(
        "--strip-headers-footers",
        choices=("default", "on", "off"),
        default="default",
        help="Override pdf-text strip_headers_footers for this run only",
    )
    parser.add_argument(
        "--max-embedded-chunk-ratio-drop",
        type=float,
        default=0.05,
        help="Maximum allowed drop in embedded chunk ratio vs baseline",
    )
    parser.add_argument(
        "--enable-layout-reading-order",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable layout reading-order rebuilding for this run",
    )
    parser.add_argument(
        "--max-layout-reading-order-pages-drop",
        type=int,
        default=0,
        help="Maximum allowed drop in pages where layout reading-order was applied",
    )
    parser.add_argument(
        "--max-layout-reading-order-page-ratio-drop",
        type=float,
        default=0.05,
        help="Maximum allowed drop in layout reading-order applied page ratio",
    )
    parser.add_argument(
        "--enable-table-structure",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable the table-structure enrichment stage for this run",
    )
    parser.add_argument(
        "--table-output-format",
        choices=("markdown", "tsv"),
        default=None,
        help="Rendered output format for the table-structure stage",
    )
    parser.add_argument(
        "--table-header-rows",
        type=int,
        default=None,
        help="Header row count passed to the table-structure stage",
    )
    parser.add_argument(
        "--max-table-rendered-ready-ratio-drop",
        type=float,
        default=0.05,
        help="Maximum allowed drop in table rendered_ready_ratio vs baseline",
    )
    parser.add_argument(
        "--max-table-blocks-with-cells-drop",
        type=int,
        default=0,
        help="Maximum allowed drop in table blocks carrying cells metadata vs baseline",
    )
    parser.add_argument(
        "--max-directory-recognition-drop",
        type=float,
        default=0.05,
        help="Maximum allowed drop in TOC/LEP recognition rate",
    )
    parser.add_argument(
        "--max-chapter-coverage-drop",
        type=float,
        default=0.05,
        help="Maximum allowed drop in chapter coverage rate",
    )
    parser.add_argument(
        "--max-noise-ratio-increase",
        type=float,
        default=0.05,
        help="Maximum allowed increase in structure noise ratio",
    )
    parser.add_argument(
        "--max-heading-body-binding-drop",
        type=float,
        default=0.05,
        help="Maximum allowed drop in heading-body binding rate",
    )
    parser.add_argument(
        "--max-evidence-binding-strength-drop",
        type=float,
        default=0.05,
        help="Maximum allowed drop in evidence binding strength",
    )

    sub = parser.add_subparsers(dest="cmd", required=True)

    save = sub.add_parser("save", help="Run fixtures and save baseline JSON")
    save.add_argument("--pdf", action="append", required=True, help="Fixture path (repeatable)")
    save.add_argument("--out", required=True, help="Baseline output JSON path")
    save.add_argument(
        "--baseline-revision",
        help="Stable version label recorded in new snapshot metadata (default: output filename)",
    )
    save.add_argument(
        "--source-evidence-id",
        help="Portable evidence id to bind this snapshot to its source record",
    )
    save.add_argument(
        "--source-evidence-sha256",
        help="SHA-256 of the source evidence artifact; requires --source-evidence-id",
    )
    save.add_argument(
        "--source-evidence-provenance",
        choices=("exact_commit_run", "count_aligned_recorded_measurement", "opaque_historical_digest"),
        help="Evidence strength; required when a source evidence id and digest are provided",
    )
    save.set_defaults(func=_cmd_save)

    check = sub.add_parser("check", help="Re-run fixtures and diff against baseline")
    check.add_argument("--pdf", action="append", default=[], help="Fixture path (repeatable, default = baseline list)")
    check.add_argument("--baseline", required=True, help="Baseline JSON path written by `save`")
    check.add_argument("--max-very-short-delta", type=float, default=0.01)
    check.add_argument("--max-block-count-delta-pct", type=float, default=0.05)
    check.add_argument("--max-page-count-delta", type=int, default=0)
    check.add_argument("--max-numeric-heavy-delta", type=int, default=2)
    check.add_argument("--max-header-footer-delta", type=int, default=2)
    check.set_defaults(func=_cmd_check)

    check_suite = sub.add_parser("check-suite", help="Run a fixed batch of baseline checks")
    check_suite.add_argument(
        "--suite",
        default=str(ROOT / "var" / "regression" / "suite.json"),
        help="Suite JSON path listing baseline files (default: %(default)s)",
    )
    check_suite.add_argument("--max-very-short-delta", type=float, default=0.01)
    check_suite.add_argument("--max-block-count-delta-pct", type=float, default=0.05)
    check_suite.add_argument("--max-page-count-delta", type=int, default=0)
    check_suite.add_argument("--max-numeric-heavy-delta", type=int, default=2)
    check_suite.add_argument("--max-header-footer-delta", type=int, default=2)
    check_suite.add_argument(
        "--include-tag",
        action="append",
        dest="include_tags",
        default=[],
        help="Include entries with this tag (default skips 'slow'-tagged entries)",
    )
    check_suite.add_argument(
        "--require-verified-corpus",
        action="store_true",
        dest="require_verified_corpus",
        help=(
            "Fail when the corpus manifest is not fully verified (missing baseline/"
            "fixture, empty fixture set, or fixture hash drift). Release acceptance mode."
        ),
    )
    check_suite.set_defaults(func=_cmd_check_suite)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

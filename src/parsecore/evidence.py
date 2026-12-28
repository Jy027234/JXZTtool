"""Read field evidence from a single sealed, current publication.

An evidence reference is a lookup key. The host supplies its own source digest
and authorization scope, and repeats this lookup at the point of acceptance.
"""

from collections import Counter, defaultdict
from collections.abc import Iterator
import re
from typing import Any

from .excel_parser import _excel_cell_ref
from .run_store import require_formal_run, StalePublicationError


def _current(runtime, tenant_id, doc_id, run_id, source_sha256):
    if any(not isinstance(s, str) or not s.strip() or s != s.strip()
           for s in (tenant_id, doc_id, run_id, source_sha256)):
        raise ValueError("invalid_evidence_scope")
    if not re.fullmatch("[0-9a-f]{64}", source_sha256):
        raise ValueError("invalid_source_sha256")
    if not runtime.run_publication_ready or runtime.run_store is None:
        raise RuntimeError("publication_unavailable")
    snapshot = runtime.run_store.read_published_snapshot(
        tenant_id=tenant_id, doc_id=doc_id, view_types=("records", "index_manifest"),
    )
    if not snapshot:
        raise ValueError("no_formal_publication")
    publication = snapshot["publication"]
    try:
        require_formal_run(publication, run_id)
    except StalePublicationError as exc:
        raise ValueError("publication_rejected_stale") from exc
    record = snapshot["record"]
    if (record.tenant_id, record.doc_id, record.parse_run_id) != (tenant_id, doc_id, run_id):
        raise ValueError("invalid_evidence_scope")
    if not record.sealed_at or record.execution_status != "succeeded":
        raise ValueError("incomplete_run")
    artifacts = snapshot["artifacts"]
    manifests = artifacts.views.get("index_manifest", ())
    if (len(manifests) != 1 or manifests[0].get("source_hash_status") != "verified"
            or manifests[0].get("source_hash_algorithm") != "sha256"
            or manifests[0].get("source_hash") != source_sha256 or record.source_version != source_sha256):
        raise ValueError("source_mismatch")
    return record, publication, artifacts


def _pdf_snapshot(runtime, tenant_id, doc_id, run_id, source_sha256, key, label):
    record, publication, artifacts = _current(runtime, tenant_id, doc_id, run_id, source_sha256)
    matches = [
        (block.block_id, block.metadata[key])
        for block in artifacts.blocks
        if block.type == "title" and key in (block.metadata or {})
    ]
    if len(matches) != 1:
        raise ValueError(f"{label}_missing_or_ambiguous")
    block_id, observation = matches[0]
    if not isinstance(observation, dict) or observation.get("error"):
        raise ValueError(f"{key}_unavailable")
    return {
        "tenant_id": tenant_id, "doc_id": doc_id, "run_id": run_id,
        "source_sha256": source_sha256, "artifact_id": f"{run_id}:{block_id}",
        "publication_generation": publication["publication_generation"],
        "is_formal_version": True, "validation_status": record.validation_status,
        label: observation,
    }


def read_pdf_header(runtime, *, tenant_id: str, doc_id: str, run_id: str,
                    source_sha256: str) -> dict[str, Any]:
    """Return the stored first-page observations, never OCR a changed source on read."""
    snapshot = _pdf_snapshot(runtime, tenant_id, doc_id, run_id, source_sha256, "header_evidence", "header")
    header = snapshot["header"]
    if not header.get("channels") or header.get("page") != 1:
        raise ValueError("header_evidence_unavailable")
    return snapshot


def read_pdf_pages(runtime, *, tenant_id: str, doc_id: str, run_id: str,
                   source_sha256: str) -> dict[str, Any]:
    """Read only the page observations of the pinned formal publication."""
    snapshot = _pdf_snapshot(runtime, tenant_id, doc_id, run_id, source_sha256,
                             "page_evidence", "page_evidence")
    pages = snapshot["page_evidence"].get("pages")
    if (not isinstance(pages, list) or not pages
            or snapshot["page_evidence"].get("page_count") != len(pages)
            or any(not isinstance(page, dict) or page.get("error") or page.get("page") != number
                   for number, page in enumerate(pages, 1))):
        raise ValueError("page_evidence_unavailable")
    return snapshot


def _form_fields(blocks):
    """Isolated one-row Excel forms have no data rows in the records view.

    Use alternating label/value cells, ignoring merged continuations. Only
    unique labels on the same sheet can be used as context for these fields.
    """
    forms = defaultdict(list)
    for block in blocks:
        meta = block.metadata or {}
        sheet = meta.get("sheet_name")
        rows = meta.get("cells") or []
        if not sheet or len(rows) != 1 or meta.get("truncated") or meta.get("cells_truncated"):
            continue
        # Only accept whole key/value rows starting at the first column.
        match = re.fullmatch(r"A([1-9][0-9]*):[A-Z]{1,3}\1", str(meta.get("cell_range")))
        if not match:
            continue
        continuation = set()
        for span in meta.get("merged_cells", ()):
            start = span["col_index"]
            continuation.update(range(start + 1, start + span["col_span"]))
        cells = [(i, str(value).strip() if value is not None else "")
                 for i, value in enumerate(rows[0]) if i not in continuation]
        for (_, label), (col, value) in zip(cells[::2], cells[1::2]):
            if not label or not value:
                continue
            cell = _excel_cell_ref(int(match[1]), col + 1)
            forms[sheet].append((block.block_id, label, value, cell))
    for sheet, pairs in forms.items():
        counts = Counter(label for _, label, _, _ in pairs)
        context = {label: value for _, label, value, _ in pairs if counts[label] == 1}
        for block_id, label, value, cell in pairs:
            if counts[label] == 1:
                yield dict(record_id=f"{block_id}:{cell}", field=label, raw_value=value,
                           unit=None, sheet_name=sheet, cell=cell, context=context,
                           quality_signal_codes=["form_label_value_pair"])


def _fields(artifacts):
    for row in artifacts.views.get("records", ()):
        fields = row.get("fields") or {}
        for field, location in (row.get("field_locators") or {}).items():
            if not fields.get(field) or not location.get("sheet_name") or not location.get("cell"):
                continue
            yield dict(record_id=row["record_id"], field=field, raw_value=fields[field],
                       unit=(row.get("field_units") or {}).get(field), context=fields,
                       sheet_name=location["sheet_name"], cell=location["cell"],
                       quality_signal_codes=list(row.get("quality_signal_codes") or []))
    yield from _form_fields(artifacts.blocks)


def iter_fields(runtime, *, tenant_id: str, doc_id: str, run_id: str,
                source_sha256: str) -> Iterator[dict[str, Any]]:
    """One pinned snapshot, including its source identity and all record rows."""
    record, publication, artifacts = _current(runtime, tenant_id, doc_id, run_id, source_sha256)
    for item in _fields(artifacts):
        signals = list(item["quality_signal_codes"])
        if record.validation_status != "passed":
            signals.append("reviewed_" + record.validation_status)
        yield {
            **item, "context": dict(item["context"]), "quality_signal_codes": signals,
            "tenant_id": tenant_id, "doc_id": doc_id, "run_id": run_id,
            "source_sha256": source_sha256, "is_formal_version": True,
            "publication_generation": publication["publication_generation"],
            "artifact_id": f"{run_id}:{item['record_id']}", "locator_precision": "cell",
        }


def read_field(runtime, *, tenant_id: str, doc_id: str, run_id: str, source_sha256: str,
               record_id: str, field: str) -> dict[str, Any]:
    """Resolve a unique original field again, without trusting a client's value."""
    matches = [item for item in iter_fields(
        runtime, tenant_id=tenant_id, doc_id=doc_id, run_id=run_id, source_sha256=source_sha256
    ) if item["record_id"] == record_id and item["field"] == field]
    if len(matches) != 1:
        raise ValueError("field_missing_or_ambiguous")
    return matches[0]

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
from shutil import rmtree
import stat
from typing import Any
from uuid import uuid4

from .exports import _normalize_dataset, _normalize_format, write_structured_projection
from .private_files import ensure_private_directory, harden_private_file, write_private_bytes


_LOGGER = logging.getLogger(__name__)
_EXPORT_PACKAGE_NAME = re.compile(r"exp_[0-9a-f]{32}")


DEFAULT_EXPORTS: tuple[tuple[str, str], ...] = (
    ("tables", "csv"),
    ("quality_signals", "jsonl"),
    ("coverage", "jsonl"),
    ("parse_units", "tsv"),
)


def create_export_package(
    payload: dict[str, Any],
    output_dir: str | Path,
    *,
    formats: dict[str, str] | None = None,
    includes: list[str] | tuple[str, ...] | None = None,
    filters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create an isolated export package and return its manifest."""
    export_id = f"exp_{uuid4().hex}"
    filtered_payload = _filtered_payload(payload, filters or {})
    requested_specs = _export_specs(includes=includes, formats=formats)
    manifest: dict[str, Any] = {
        "manifest_schema_version": "2026-05",
        "export_id": export_id,
        "doc_id": payload.get("doc_id"),
        "tenant_id": payload.get("tenant_id"),
        "schema_version": payload.get("schema_version"),
        "parse_run_id": payload.get("parse_run_id"),
        "publication": payload.get("publication"),
        "profile": payload.get("profile"),
        "profile_resolution": payload.get("profile_resolution"),
        "state": "done",
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "request": {
            "include": [dataset for dataset, _format in requested_specs],
            "formats": {dataset: format_name for dataset, format_name in requested_specs},
            "filters": filters or {},
        },
        "files": [],
    }

    package_dir = ensure_private_directory(
        Path(output_dir).expanduser() / export_id,
        allowed_root=output_dir,
        exist_ok=False,
    )
    try:
        for dataset, format_name in requested_specs:
            filename = f"{dataset}.{format_name}"
            path = export_file_path(package_dir.parent, export_id, filename)
            exported = write_structured_projection(
                filtered_payload,
                dataset=dataset,
                format=format_name,
                path=path,
            )
            harden_private_file(path)
            manifest["files"].append(
                {
                    "dataset": dataset,
                    "format": format_name,
                    "path": filename,
                    "content_type": exported["content_type"],
                    "bytes": exported["bytes"],
                    "records": _record_count(filtered_payload.get(dataset)),
                }
            )

        manifest_bytes = json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
        write_private_bytes(package_dir, "manifest.json", manifest_bytes)
    except BaseException:
        try:
            rmtree(package_dir)
        except OSError:
            _LOGGER.warning("Could not remove incomplete export package %s", export_id, exc_info=True)
        raise
    return manifest


def load_export_manifest(output_dir: str | Path, export_id: str) -> dict[str, Any]:
    manifest_path = export_file_path(output_dir, export_id, "manifest.json")
    with manifest_path.open("r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    if not isinstance(manifest, dict):
        raise ValueError("invalid_export_manifest")
    return manifest


def list_expired_export_packages(
    output_dir: str | Path,
    *,
    retention_seconds: int,
) -> dict[str, Any]:
    """Report complete export packages past their retention period."""

    if retention_seconds < 0:
        raise ValueError("invalid_export_retention")
    root = Path(output_dir).expanduser()
    if root.is_symlink() or root.is_junction():
        raise ValueError("invalid_export_root")
    root = root.resolve()
    if root.exists() and not root.is_dir():
        raise ValueError("invalid_export_root")

    observed_at = datetime.now(timezone.utc)
    expired: list[dict[str, Any]] = []
    skipped: list[str] = []
    packages = sorted(root.iterdir()) if root.is_dir() else []
    for package in packages:
        if not _EXPORT_PACKAGE_NAME.fullmatch(package.name):
            continue
        try:
            created_at, size = _completed_export_package_info(package)
            age = (observed_at - created_at).total_seconds()
        except (OSError, OverflowError, ValueError):
            skipped.append(package.name)
            continue
        if age >= retention_seconds:
            expired.append({
                "export_id": package.name,
                "created_at": created_at.isoformat(),
                "bytes": size,
            })
    return {
        "export_root": str(root),
        "retention_seconds": retention_seconds,
        "expired_count": len(expired),
        "expired_bytes": sum(package["bytes"] for package in expired),
        "expired_packages": expired,
        "skipped_packages": skipped,
    }


def _completed_export_package_info(package: Path) -> tuple[datetime, int]:
    if package.is_symlink() or package.is_junction() or not package.is_dir():
        raise ValueError("invalid_export_package")
    manifest_bytes = _export_package_file_size(package / "manifest.json")
    manifest = load_export_manifest(package.parent, package.name)
    files = manifest.get("files")
    created = manifest.get("created_at")
    if (
        manifest.get("export_id") != package.name
        or manifest.get("state") != "done"
        or not isinstance(created, str)
        or not isinstance(files, list)
    ):
        raise ValueError("invalid_export_manifest")
    created_at = datetime.fromisoformat(created)
    if created_at.tzinfo is None:
        raise ValueError("invalid_export_manifest")

    file_sizes: dict[str, int] = {}
    for entry in files:
        if not isinstance(entry, dict) or not isinstance(filename := entry.get("path"), str):
            raise ValueError("invalid_export_manifest")
        _validate_export_filename(filename)
        if filename == "manifest.json":
            raise ValueError("invalid_export_manifest")
        size = _export_package_file_size(package / filename)
        if type(entry.get("bytes")) is not int or size != entry["bytes"]:
            raise ValueError("invalid_export_package_file")
        file_sizes[filename] = size
    return created_at, manifest_bytes + sum(file_sizes.values())


def _export_package_file_size(path: Path) -> int:
    file_stat = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(file_stat.st_mode) or (
        getattr(file_stat, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("invalid_export_package_file")
    return file_stat.st_size


def export_file_path(output_dir: str | Path, export_id: str, filename: str) -> Path:
    package_dir = _export_package_dir(output_dir, export_id)
    name = str(filename)
    _validate_export_filename(name)
    resolved = (package_dir / name).resolve()
    if resolved != package_dir and package_dir not in resolved.parents:
        raise ValueError("invalid_export_path")
    return resolved


def _validate_export_filename(filename: str) -> None:
    path = Path(filename)
    if path.is_absolute() or path.name != filename or filename in {"", ".", ".."}:
        raise ValueError("invalid_export_filename")


def _export_package_dir(output_dir: str | Path, export_id: str) -> Path:
    root = Path(output_dir).expanduser().resolve()
    export_name = Path(str(export_id))
    if export_name.is_absolute() or export_name.name != str(export_id) or str(export_id) in {"", ".", ".."}:
        raise ValueError("invalid_export_id")
    return (root / str(export_id)).resolve()


def _export_specs(
    *,
    includes: list[str] | tuple[str, ...] | None,
    formats: dict[str, str] | None,
) -> list[tuple[str, str]]:
    if includes is None:
        datasets = [dataset for dataset, _format in DEFAULT_EXPORTS]
    else:
        datasets = [str(dataset) for dataset in includes]

    default_formats = dict(DEFAULT_EXPORTS)
    configured_formats = formats or {}
    specs: list[tuple[str, str]] = []
    for dataset in datasets:
        format_name = str(configured_formats.get(dataset, default_formats.get(dataset, "jsonl")))
        _validate_export_filename(f"{dataset}.{format_name}")
        _normalize_dataset(dataset)
        _normalize_format(format_name)
        specs.append((dataset, format_name))
    return specs


def _filtered_payload(payload: dict[str, Any], filters: dict[str, Any]) -> dict[str, Any]:
    filtered = dict(payload)
    severity_filter = _severity_filter(filters.get("severity"))
    quality_signal_filter = _string_filter(filters.get("quality_signal") or filters.get("quality_signals"))
    field_filters = _field_filters(filters)
    page_range = _page_range(filters.get("page_range"))

    for dataset in ("pages", "lines", "tables", "quality_signals", "coverage", "parse_units", "records", "reader"):
        rows = filtered.get(dataset)
        if dataset == "coverage" and isinstance(rows, dict):
            rows = rows.get("pages")
        if not isinstance(rows, list):
            continue
        kept = rows
        if dataset == "quality_signals" and severity_filter is not None:
            kept = [
                row
                for row in kept
                if not isinstance(row, dict) or str(row.get("severity")) in severity_filter
            ]
        if dataset == "quality_signals" and quality_signal_filter is not None:
            kept = [
                row
                for row in kept
                if not isinstance(row, dict) or str(row.get("code")) in quality_signal_filter
            ]
        if dataset == "records" and quality_signal_filter is not None:
            kept = [
                row
                for row in kept
                if not isinstance(row, dict) or _record_has_quality_signal(row, quality_signal_filter)
            ]
        if dataset in {"coverage", "reader"} and quality_signal_filter is not None:
            kept = [
                row
                for row in kept
                if not isinstance(row, dict) or _row_has_quality_signal(row, quality_signal_filter)
            ]
        if dataset == "records" and field_filters:
            kept = [
                row
                for row in kept
                if not isinstance(row, dict) or _record_matches_fields(row, field_filters)
            ]
        if page_range is not None:
            kept = [
                row
                for row in kept
                if not isinstance(row, dict) or _row_overlaps_page_range(row, page_range)
            ]
        filtered[dataset] = kept

    return filtered


def _severity_filter(raw: Any) -> set[str] | None:
    return _string_filter(raw)


def _string_filter(raw: Any) -> set[str] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return {raw}
    if isinstance(raw, (list, tuple, set)):
        return {str(value) for value in raw}
    return {str(raw)}


def _field_filters(filters: dict[str, Any]) -> dict[str, str]:
    raw = filters.get("fields")
    if raw is None:
        raw = filters.get("field_filters")
    normalized: dict[str, str] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            field_name = str(key or "").strip()
            if field_name:
                normalized[field_name] = str(value or "").strip()
    field_name = str(filters.get("field") or filters.get("field_name") or "").strip()
    if field_name:
        normalized[field_name] = str(filters.get("value") or "").strip()
    return normalized


def _record_has_quality_signal(row: dict[str, Any], allowed: set[str]) -> bool:
    return bool({str(code or "") for code in list(row.get("quality_signal_codes") or [])} & allowed)


def _row_has_quality_signal(row: dict[str, Any], allowed: set[str]) -> bool:
    return bool({str(code or "") for code in list(row.get("quality_signal_codes") or [])} & allowed)


def _record_matches_fields(row: dict[str, Any], field_filters: dict[str, str]) -> bool:
    fields = row.get("fields")
    if not isinstance(fields, dict):
        return False
    for field_name, expected in field_filters.items():
        if field_name not in fields:
            return False
        value = fields.get(field_name)
        if expected and expected.lower() not in _field_text(value).lower():
            return False
        if not expected and not _field_text(value).strip():
            return False
    return True


def _field_text(value: Any) -> str:
    if isinstance(value, dict):
        return " ".join(str(item or "") for item in value.values())
    if isinstance(value, (list, tuple)):
        return " ".join(str(item or "") for item in value)
    return str(value or "")


def _page_range(raw: Any) -> tuple[int, int] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("invalid_export_filter")
    try:
        start = int(raw.get("start", 1))
        end = int(raw.get("end", start))
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError("invalid_export_filter") from exc
    if start > end:
        raise ValueError("invalid_export_filter")
    return start, end


def _row_overlaps_page_range(row: dict[str, Any], page_range: tuple[int, int]) -> bool:
    range_start, range_end = page_range
    if row.get("page_number") is not None:
        page_number = int(row["page_number"])
        return range_start <= page_number <= range_end

    page_start = row.get("page_start")
    page_end = row.get("page_end")
    if page_start is None and page_end is None:
        return True
    if page_start is None:
        page_start = page_end
    if page_end is None:
        page_end = page_start
    return int(page_start) <= range_end and int(page_end) >= range_start


def _record_count(rows: Any) -> int:
    return len(rows) if isinstance(rows, list) else 0


__all__ = ["create_export_package", "load_export_manifest", "export_file_path"]

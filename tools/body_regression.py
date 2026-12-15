"""Check reviewed, single-page body windows without storing document text."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from parsecore.config import load_settings
from parsecore.models import BlockType, ParseRequest
from parsecore.parsers import build_parser
from parsecore.pdf_parts import create_pdf_part_files
from tools.corpus_manifest import file_sha256
from tools.provider_gold_evaluation import _compact


FIXTURES = ROOT / "fixtures" / "provider-evaluation"


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def load_windows():
    labels = {
        (page["document_id"], page["page_number"]): page
        for name in ("gold-review-queue-v1.json", "sap-reader-pages.json")
        for page in _read(FIXTURES / name)["pages"]
    }
    documents = _read(FIXTURES / "body-windows.json")["documents"]
    for document in documents:
        name = document["document_id"]
        if "baseline" in document:
            fixture, = _read(ROOT / "var" / "regression" / document["baseline"])["fixtures"]
            document["source"] = fixture["fixture_relative_path"]
            document["sha256"] = fixture["fixture_sha256"]
        for window in document["windows"]:
            label = labels[name, window["page"]]
            if "baseline" not in document:
                review = label["review"]
                for key, field in (("source", "fixture_relative_path"), ("sha256", "sha256")):
                    if document.setdefault(key, review[field]) != review[field]:
                        raise ValueError(f"Inconsistent sources for {name}")
            ordered = label["expected"]["orderedAnchors"]
            selected = []
            for item in window.get("anchors", range(len(ordered))):
                if isinstance(item, int):
                    anchor = ordered[item]
                else:
                    # Select only the words checked against the source image.
                    start, end = item["words"]
                    anchor = " ".join(ordered[item["index"]].split()[start:end])
                selected.append(_compact(anchor))
            counts = window.setdefault("counts", [1] * len(selected))
            if not selected or not all(selected) or len(counts) != len(selected) or min(counts) < 1:
                raise ValueError(f"Invalid anchors for {name} page {window['page']}")
            window["anchors"] = selected
    return documents


def check_blocks(blocks, window):
    """Count inside individual paragraphs so a broken anchor cannot pass by concatenation."""
    content = [b for b in blocks if b.type != BlockType.TITLE]
    texts = [_compact(b.content) if b.type == BlockType.PARAGRAPH else "" for b in content]
    issues = []
    previous = None
    for index, (anchor, expected) in enumerate(zip(window["anchors"], window["counts"], strict=True)):
        count = sum(text.count(anchor) for text in texts)
        if count != expected:
            issues.append({"reason": "anchor_count", "anchor": index, "actual": count, "expected": expected})
        if not count:
            continue
        position = next((i, text.index(anchor)) for i, text in enumerate(texts) if anchor in text)
        if previous is not None:
            if position <= previous:
                issues.append({"reason": "anchor_order", "anchor": index})
            elif window.get("separate") and position[0] == previous[0]:
                issues.append({"reason": "merged_sections", "anchor": index})
        previous = position
    if "kinds" in window and [b.type.value for b in content] != window["kinds"]:
        issues.append({"reason": "block_order"})
    if window.get("ocr") and not any(b.metadata.get("ocr_fallback_used") for b in content):
        issues.append({"reason": "ocr_not_applied"})
    if any(b.metadata.get("ocr_error_reason") or b.metadata.get("ocr_region_failures") for b in content):
        issues.append({"reason": "ocr_incomplete"})
    return issues


def _check_page(parser, name, window, part):
    try:
        blocks = parser.parse(ParseRequest(
            doc_id=f"body-{name}-{window['page']}",
            file_path=part["target_path"],
            media_type="application/pdf",
            options={"parse_cache": False, "ocr_cache": False},
        ))
    except Exception as exc:
        # Keep the document/page in the report, never provider text or paths.
        return [{"reason": "parse_failed", "error_type": type(exc).__name__}]
    return check_blocks(blocks, window)


def run(documents, fixture_root, parser):
    results = []
    for document in documents:
        name = document["document_id"]
        source = fixture_root / document["source"] if fixture_root else None
        if not source or not source.is_file():
            results.append({"document": name, "status": "unverified", "reason": "fixture_missing"})
            continue
        if file_sha256(source) != document["sha256"]:
            results.append({"document": name, "status": "unverified", "reason": "hash_drift"})
            continue
        with TemporaryDirectory(prefix="parsecore-body-") as temp:
            parts = [
                {"page_start": w["page"], "page_end": w["page"],
                 "target_path": str(Path(temp) / f"page-{w['page']}.pdf")}
                for w in document["windows"]
            ]
            create_pdf_part_files(str(source), parts)
            for window, part in zip(document["windows"], parts, strict=True):
                issues = _check_page(parser, name, window, part)
                results.append({
                    "document": name, "page": window["page"], "anchors": len(window["anchors"]),
                    "status": "failed" if issues else "passed", "issues": issues,
                })
    statuses = {r["status"] for r in results}
    status = "passed" if statuses == {"passed"} else "unverified"
    if "failed" in statuses:
        status = "failed"
    return {"status": status, "windows": results}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--fixture-root", type=Path, default=os.getenv("PARSECORE_REGRESSION_FIXTURE_ROOT"))
    cli.add_argument("--out", type=Path)
    args = cli.parse_args()
    settings = load_settings(ROOT / "parsecore.toml")
    config = next(item for item in settings.parsers if item.name == "pdf-text")
    if settings.providers.ocr.provider != "rapidocr":
        cli.error("This check requires local RapidOCR")
    parser = build_parser(
        config.name, media_types=config.media_types, extensions=config.extensions,
        options=config.options, ocr_provider_settings=settings.providers.ocr,
    )
    report = run(load_windows(), args.fixture_root, parser)
    output = json.dumps(report, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(output + "\n", encoding="utf-8")
    print(output)
    return {"passed": 0, "failed": 1, "unverified": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())

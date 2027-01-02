from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass, field as _dc_field, replace
from functools import partial
import hashlib
import importlib
import importlib.util
import inspect
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from threading import RLock
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
import xml.etree.ElementTree as ET
import zipfile

from .capabilities import known_parser_names
from .config import OcrProviderSettings
from .contracts import ParserAdapter
from .excel_parser import ExcelParser
from .provider_metadata import (
    _BUILTIN_ADAPTER_VERSION,
    _BUILTIN_PROVIDER_VERSION,
    _provider_metadata,
    source_title,
)
from .garble import detect_page_garble_reason
from .models import Block, BlockType, ParseRequest, SemanticRole
from .ocr import OcrConfigurationError, OcrRequestError, RapidOcrEngineAdapter, build_ocr_engine
from .ocr_cache import (
    PageOcrCache,
    get_default_cache,
    ocr_cache_identity,
)
from .pdf_page_order import build_page_content_sequence as _build_page_content_sequence, native_table_breaks
from .pdf_page_evidence import extract_pdf_pages
from .pdf_body_recovery import has_offpage_cid_lines
from .pdf_region_review import review_displaced_regions
from .pdf_cell_recovery import corroborate_numeric_order, inspect_cell, verify_visual_blanks
from .pdf_native_review import corroborated_native_page, native_review_document, review_clipped_body, review_native_cells
from .pdf_missing_lines import find_missing_lines, find_unread_rows, read_trace_candidate, recover_missing_lines
from .pdf_numeric_review import review_numeric_lines
from .pdf_second_read import corroborate_cell, second_read_identity, second_reader
from .pdf_ocr_conflicts import group_fragment_evidence, mark_body_conflicts
from .pdf_table_structure import is_indented_prose, reconcile_prose
from .pdf_scan_layout import column_groups, grid_cells, ruled_grid
from .pdf_page_order import figure_text_breaks as _find_figure_text_breaks
from .pdf_table_rows import (
    PdfIplRowExtractionError,
    recover_pdf_ipl_table_rows as _recover_pdf_ipl_table_rows,
)
from .tables import (
    GridCell,
    TableGrid,
    grid_from_cells,
    render_markdown as _render_table_markdown,
)


_DEFAULT_OCR_PROVIDER_SETTINGS = OcrProviderSettings(
    enabled=True,
    provider="rapidocr",
)

_LOGGER = logging.getLogger(__name__)

_PDF_OCR_OUTPUT_VERSION = "2027-01-glyph-coverage-v20"


def _pdf_ocr_cache_identity(
    settings: Any,
    *,
    render_resolution: int,
    confidence_threshold: float,
    merge_line_gap_ratio: float,
    min_cid_tokens: int,
    min_cid_char_ratio: float,
) -> tuple[str, str]:
    """Identify both the OCR engine and the PDF settings that shape its text.

    The shared provider identity covers engine options, but the PDF adapter also
    filters low-confidence lines and groups OCR lines using local settings. Those
    values must invalidate cached page output too.
    """

    provider_tag, provider_options = ocr_cache_identity(settings)
    provider_enabled = (
        settings.get("enabled", True)
        if isinstance(settings, Mapping)
        else getattr(settings, "enabled", True)
    )
    pdf_options = repr(
        (
            _PDF_OCR_OUTPUT_VERSION,
            second_read_identity(),
            provider_options,
            bool(provider_enabled),
            int(render_resolution),
            float(confidence_threshold),
            float(merge_line_gap_ratio),
            int(min_cid_tokens),
            float(min_cid_char_ratio),
        )
    )
    return provider_tag, hashlib.sha256(pdf_options.encode("utf-8")).hexdigest()[:16]

_DOCX_NOISE_ROLES = {
    SemanticRole.HEADER_FOOTER.value,
    SemanticRole.PARSE_ARTIFACT.value,
    SemanticRole.VERSION_CELL.value,
    SemanticRole.PAGE_REF_CELL.value,
}

_DOCX_ROMAN_PAGE_PATTERN = r"[IVXLCDMⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]{1,10}(?:\s*至\s*[IVXLCDMⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]{1,10})?"
_DOCX_PAGE_REF_CORE_PATTERN = (
    r"(?:[A-Z]?\d+(?:[-./]\d+)+|"
    + _DOCX_ROMAN_PAGE_PATTERN
    + r"|[一二三四五六七八九十百千]+/\d+)"
)
_DOCX_PAGE_REF_PATTERN = re.compile(
    rf"^\s*(?:页码\s*[:：]\s*)?(?P<label>{_DOCX_PAGE_REF_CORE_PATTERN})\s*$",
    re.IGNORECASE,
)
_DOCX_TRAILING_PAGE_REF_PATTERN = re.compile(
    rf"(?P<label>{_DOCX_PAGE_REF_CORE_PATTERN})\s*$",
    re.IGNORECASE,
)
_DOCX_VERSION_PATTERN = re.compile(
    r"^\s*(?:R\d+(?:TR?\d+)?|Rev(?:ision)?\s*[A-Z0-9.-]+|版次(?:/修订)?|修订(?:记录)?|版本(?:号)?|版号)\s*$",
    re.IGNORECASE,
)
_DOCX_DATE_PATTERN = re.compile(r"^\s*\d{4}[-/.]\d{1,2}[-/.]\d{1,2}\s*$")
_DOCX_TMP_ARTIFACT_PATTERN = re.compile(r"^\s*tmp[\\/_ .-].*", re.IGNORECASE)
_DOCX_NUMBERED_HEADING_PATTERN = re.compile(
    r"^\s*(?P<number>(?:\d+(?:\.\d+)+|\d+))(?:[.、)])?\s*(?P<title>.+?)\s*$"
)
_DOCX_CHAPTER_HEADING_PATTERN = re.compile(
    r"^\s*(?P<number>第[\d一二三四五六七八九十百千]+[章节条款])\s*(?P<title>.+?)\s*$"
)
_DOCX_APPENDIX_HEADING_PATTERN = re.compile(
    r"^\s*(?P<number>(?:附录|附件|Appendix|Annex)\s*[A-Z0-9一二三四五六七八九十]*)\s*(?P<title>.*)$",
    re.IGNORECASE,
)
_DOCX_HEADING_STYLE_PATTERN = re.compile(r"(?:heading|标题)", re.IGNORECASE)
_DOCX_TOC_HEADING_PATTERN = re.compile(r"^\s*(?:目录|目次|CONTENTS?|TABLE OF CONTENTS)\s*$", re.IGNORECASE)
_DOCX_LEP_HEADING_PATTERN = re.compile(
    r"(?:有效页清单|LIST OF EFFECTIVE PAGES)",
    re.IGNORECASE,
)
_DOCX_REVISION_HEADING_PATTERN = re.compile(
    r"(?:修订记录|修订页|版次表|版次/修订|RECORD OF REVISIONS|REVISION(?:\s+RECORD|\s+HISTORY)?)",
    re.IGNORECASE,
)
_DOCX_DISTRIBUTION_HEADING_PATTERN = re.compile(
    r"(?:分发清单|放行人员清单|外委单位清单|DISTRIBUTION LIST|AUTHORIZED RELEASE|VENDOR LIST)",
    re.IGNORECASE,
)
_DOCX_SIGNATURE_HEADING_PATTERN = re.compile(
    r"(?:签字|签署|批准|审批|SIGNATURE|APPROVAL)",
    re.IGNORECASE,
)
_DOCX_HEADER_FOOTER_PATTERN = re.compile(
    r"^\s*(?:页码\s*[:：]\s*)?(?:第\s*\d+\s*页|Page\s+\d+|[A-Z]{2,}\s+\d+(?:\.\d+)*)\s*$",
    re.IGNORECASE,
)
_OCR_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
_PDF_SYMBOL_PRIVATE_GLYPHS = frozenset("\uf02d\uf0ae\uf0a3")
_PDF_SYMBOL_LINE_CHARACTERS = _PDF_SYMBOL_PRIVATE_GLYPHS | frozenset(" -\t")
_PDF_SYMBOL_UNICODE_MAP = {"\uf02d": "-", "\uf0ae": "→", "\uf0a3": "≤"}

# Pages with explicit table/figure markers are the most useful targets for
# the expensive pdfplumber pass.  The adaptive route keeps those pages (and
# pages that need OCR) on the full-fidelity path while leaving ordinary
# native-text pages on the pypdf path.
_PDF_LAYOUT_HINT_PATTERN = re.compile(
    r"\b(?:tables?|removal\s+table|installation\s+table|part\s+number|"
    r"fig[-\s]?item|figures?|units\s+per\s+ass(?:y|embly)|"
    r"illustrated\s+parts\s+list)\b|图\s*\d",
    re.IGNORECASE,
)
_PDF_STRONG_TABLE_LAYOUT_HINT_PATTERN = re.compile(
    r"\b(?:removal\s+table|installation\s+table|fig[-\s]?item)\b",
    re.IGNORECASE,
)
_PDF_PROCEDURE_TABLE_LINE_PATTERN = re.compile(
    r"\b(?:removal|installation)\s+procedures?\s+tables?\s+of\s+the\s+"
    r"harness\s+components\.",
    re.IGNORECASE,
)
_PDF_PART_NUMBER_TABLE_HEADER_PATTERN = re.compile(
    r"^\s*part\s+number\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_PDF_FIGURE_LAYOUT_HINT_PATTERN = re.compile(
    r"\b(?:fig[-\s]?item|figures?|illustrated\s+parts\s+list|"
    r"image|photo|chart|diagram|part\s+number)\b|图\s*\d",
    re.IGNORECASE,
)
_PDF_LAYOUT_COLUMN_SPLIT_PATTERN = re.compile(r"\s{2,}|\t|\|")


@dataclass(slots=True)
class _DocxParseState:
    body_started: bool = False
    toc_active: bool = False
    lep_active: bool = False
    last_heading_text: str | None = None
    last_heading_role: str | None = None
    last_heading_page_type: str = "body"
    heading_context_open: bool = False


@dataclass(slots=True, frozen=True)
class _DocxParagraphInfo:
    text: str
    style: str | None = None
    outline_level: int | None = None
    has_page_break: bool = False


@dataclass(slots=True, frozen=True)
class _DocxClassification:
    block_type: BlockType
    semantic_role: str
    content: str
    page_type: str
    logical_page_label: str | None = None
    heading_level: int | None = None
    normalized_title: str | None = None
    kind: str | None = None


def _xml_local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _normalize_inline_whitespace(text: str) -> str:
    return re.sub(r"[ \t\u3000]+", " ", str(text or "")).strip()


def _docx_paragraph_info(
    paragraph: ET.Element,
    *,
    namespaces: Mapping[str, str],
) -> _DocxParagraphInfo:
    parts: list[str] = []
    has_page_break = False
    for node in paragraph.iter():
        local_name = _xml_local_name(node.tag)
        if local_name == "t" and node.text:
            parts.append(node.text)
        elif local_name == "tab":
            parts.append(" ")
        elif local_name in {"br", "cr"}:
            parts.append("\n")
            if local_name == "br":
                br_type = node.get(f"{{{namespaces['w']}}}type") or node.get("type", "")
                if br_type in {"page", "column"}:
                    has_page_break = True
        elif local_name == "lastRenderedPageBreak":
            has_page_break = True
    lines = [_normalize_inline_whitespace(item) for item in "".join(parts).splitlines()]
    text = "\n".join(item for item in lines if item).strip()

    style = None
    style_node = paragraph.find("./w:pPr/w:pStyle", namespaces)
    if style_node is not None:
        style = style_node.get(f"{{{namespaces['w']}}}val") or style_node.get("val")
    outline_level = None
    outline_node = paragraph.find("./w:pPr/w:outlineLvl", namespaces)
    if outline_node is not None:
        raw_level = outline_node.get(f"{{{namespaces['w']}}}val") or outline_node.get("val")
        try:
            outline_level = int(raw_level) + 1 if raw_level is not None else None
        except (TypeError, ValueError):
            outline_level = None
    return _DocxParagraphInfo(text=text, style=style, outline_level=outline_level, has_page_break=has_page_break)


def _docx_extract_page_label(text: str) -> str | None:
    stripped = _normalize_inline_whitespace(text)
    if not stripped:
        return None
    match = _DOCX_PAGE_REF_PATTERN.match(stripped)
    if match:
        return str(match.group("label") or "").strip() or None
    trailing = _DOCX_TRAILING_PAGE_REF_PATTERN.search(stripped)
    if trailing:
        label = str(trailing.group("label") or "").strip()
        if label and label != stripped:
            return label
    return None


def _docx_extract_numbered_heading(text: str) -> tuple[str, str, str | None, int | None] | None:
    stripped = _normalize_inline_whitespace(text)
    if not stripped:
        return None
    if _DOCX_PAGE_REF_PATTERN.match(stripped):
        return None
    logical_page = _docx_extract_page_label(stripped)
    if logical_page:
        trailing = _DOCX_TRAILING_PAGE_REF_PATTERN.search(stripped)
        if trailing is not None and trailing.start() > 0:
            stripped = stripped[: trailing.start()].rstrip()

    appendix_match = _DOCX_APPENDIX_HEADING_PATTERN.match(stripped)
    if appendix_match:
        number = _normalize_inline_whitespace(appendix_match.group("number") or "")
        title = _normalize_inline_whitespace(appendix_match.group("title") or "")
        normalized = number if not title else f"{number} {title}".strip()
        return normalized, SemanticRole.APPENDIX.value, logical_page, 1

    chapter_match = _DOCX_CHAPTER_HEADING_PATTERN.match(stripped)
    if chapter_match:
        number = _normalize_inline_whitespace(chapter_match.group("number") or "")
        title = _normalize_inline_whitespace(chapter_match.group("title") or "")
        normalized = number if not title else f"{number} {title}".strip()
        return normalized, SemanticRole.BODY_SECTION.value, logical_page, 1

    numbered_match = _DOCX_NUMBERED_HEADING_PATTERN.match(stripped)
    if numbered_match:
        number = _normalize_inline_whitespace(numbered_match.group("number") or "")
        title = _normalize_inline_whitespace(numbered_match.group("title") or "")
        if title:
            normalized = f"{number} {title}".strip()
            heading_level = number.count(".") + 1
            return normalized, SemanticRole.BODY_SECTION.value, logical_page, heading_level
    return None


def _is_docx_heading_style(style: str | None) -> bool:
    if not style:
        return False
    return _DOCX_HEADING_STYLE_PATTERN.search(style) is not None


def _classify_docx_noise(text: str) -> str | None:
    stripped = _normalize_inline_whitespace(text)
    if not stripped:
        return None
    if _DOCX_TMP_ARTIFACT_PATTERN.match(stripped):
        return SemanticRole.PARSE_ARTIFACT.value
    if _DOCX_VERSION_PATTERN.match(stripped):
        return SemanticRole.VERSION_CELL.value
    if _DOCX_PAGE_REF_PATTERN.match(stripped):
        return SemanticRole.PAGE_REF_CELL.value
    if _DOCX_HEADER_FOOTER_PATTERN.match(stripped) or _DOCX_DATE_PATTERN.match(stripped):
        return SemanticRole.HEADER_FOOTER.value
    return None


def _classify_docx_paragraph(
    info: _DocxParagraphInfo,
    *,
    state: _DocxParseState,
) -> _DocxClassification:
    stripped = info.text.strip()
    if not stripped:
        return _DocxClassification(
            block_type=BlockType.PARAGRAPH,
            semantic_role=SemanticRole.PARAGRAPH.value,
            content="",
            page_type="body",
            kind=BlockType.PARAGRAPH.value,
        )

    if _DOCX_TOC_HEADING_PATTERN.match(stripped):
        state.toc_active = True
        state.lep_active = False
        state.heading_context_open = True
        return _DocxClassification(
            block_type=BlockType.TITLE,
            semantic_role=SemanticRole.FRONT_MATTER.value,
            content=stripped,
            page_type="front_matter",
            normalized_title=stripped,
            kind=BlockType.TITLE.value,
        )

    if _DOCX_LEP_HEADING_PATTERN.search(stripped):
        state.toc_active = False
        state.lep_active = True
        state.heading_context_open = True
        return _DocxClassification(
            block_type=BlockType.TITLE,
            semantic_role=SemanticRole.FRONT_MATTER.value,
            content=_normalize_inline_whitespace(stripped),
            page_type="front_matter",
            normalized_title=_normalize_inline_whitespace(stripped),
            kind=BlockType.TITLE.value,
        )

    if _DOCX_REVISION_HEADING_PATTERN.search(stripped):
        state.toc_active = False
        state.lep_active = False
        state.heading_context_open = True
        return _DocxClassification(
            block_type=BlockType.TITLE,
            semantic_role=SemanticRole.FRONT_MATTER.value,
            content=_normalize_inline_whitespace(stripped),
            page_type="front_matter",
            normalized_title=_normalize_inline_whitespace(stripped),
            kind=BlockType.TITLE.value,
        )

    if _DOCX_DISTRIBUTION_HEADING_PATTERN.search(stripped):
        state.toc_active = False
        state.lep_active = False
        state.heading_context_open = True
        return _DocxClassification(
            block_type=BlockType.TITLE,
            semantic_role=SemanticRole.FRONT_MATTER.value,
            content=_normalize_inline_whitespace(stripped),
            page_type="front_matter",
            normalized_title=_normalize_inline_whitespace(stripped),
            kind=BlockType.TITLE.value,
        )

    if _DOCX_SIGNATURE_HEADING_PATTERN.search(stripped) and not state.body_started:
        state.toc_active = False
        state.lep_active = False
        state.heading_context_open = True
        return _DocxClassification(
            block_type=BlockType.TITLE,
            semantic_role=SemanticRole.FRONT_MATTER.value,
            content=_normalize_inline_whitespace(stripped),
            page_type="signature",
            normalized_title=_normalize_inline_whitespace(stripped),
            kind=BlockType.TITLE.value,
        )

    heading = _docx_extract_numbered_heading(stripped)
    if heading is not None:
        normalized_title, inferred_role, logical_page_label, heading_level = heading
        if state.body_started or _is_docx_heading_style(info.style) or inferred_role == SemanticRole.APPENDIX.value or logical_page_label is None:
            page_type = "appendix" if inferred_role == SemanticRole.APPENDIX.value else "body"
            state.body_started = inferred_role != SemanticRole.FRONT_MATTER.value
            state.toc_active = False
            state.lep_active = False
            state.heading_context_open = True
            return _DocxClassification(
                block_type=BlockType.TITLE,
                semantic_role=inferred_role,
                content=normalized_title,
                page_type=page_type,
                logical_page_label=logical_page_label,
                heading_level=info.outline_level or heading_level,
                normalized_title=normalized_title,
                kind=BlockType.TITLE.value,
            )
        state.heading_context_open = False
        return _DocxClassification(
            block_type=BlockType.PARAGRAPH,
            semantic_role=SemanticRole.TOC_ENTRY.value,
            content=normalized_title,
            page_type="toc",
            logical_page_label=logical_page_label,
            normalized_title=normalized_title,
            kind=BlockType.PARAGRAPH.value,
        )

    noise_role = _classify_docx_noise(stripped)
    if noise_role is not None:
        state.heading_context_open = False
        return _DocxClassification(
            block_type=BlockType.PARAGRAPH,
            semantic_role=noise_role,
            content=_normalize_inline_whitespace(stripped),
            page_type="body" if state.body_started else "front_matter",
            logical_page_label=_docx_extract_page_label(stripped),
            kind=BlockType.PARAGRAPH.value,
        )

    role = _infer_semantic_role(stripped)
    if role == SemanticRole.PARAGRAPH.value and state.toc_active and _docx_extract_page_label(stripped):
        role = SemanticRole.TOC_ENTRY.value
    elif role == SemanticRole.PARAGRAPH.value and state.lep_active:
        role = SemanticRole.LEP_ENTRY.value

    page_type = "body"
    if role == SemanticRole.TOC_ENTRY.value:
        page_type = "toc"
    elif role == SemanticRole.LEP_ENTRY.value or not state.body_started:
        page_type = "front_matter"
    elif state.body_started and _DOCX_APPENDIX_HEADING_PATTERN.match(stripped):
        page_type = "appendix"

    if _is_docx_heading_style(info.style) and role == SemanticRole.PARAGRAPH.value:
        state.body_started = True
        state.heading_context_open = True
        normalized_title = _normalize_inline_whitespace(stripped)
        return _DocxClassification(
            block_type=BlockType.TITLE,
            semantic_role=SemanticRole.BODY_SECTION.value,
            content=normalized_title,
            page_type="body",
            logical_page_label=_docx_extract_page_label(stripped),
            heading_level=info.outline_level,
            normalized_title=normalized_title,
            kind=BlockType.TITLE.value,
        )

    state.heading_context_open = False
    return _DocxClassification(
        block_type=BlockType.PARAGRAPH,
        semantic_role=role if state.body_started or role in {SemanticRole.TOC_ENTRY.value, SemanticRole.LEP_ENTRY.value, SemanticRole.NOTE.value, SemanticRole.WARNING.value, SemanticRole.CAUTION.value} else SemanticRole.PARAGRAPH.value,
        content=stripped,
        page_type=page_type,
        logical_page_label=_docx_extract_page_label(stripped),
        kind=BlockType.PARAGRAPH.value,
    )


_DOCX_RELATIONSHIP_NAMESPACE = "http://schemas.openxmlformats.org/package/2006/relationships"


def _docx_hyperlink_targets(archive: zipfile.ZipFile) -> dict[str, str]:
    """Map relationship ids to hyperlink targets.

    Word stores a link's URL in ``word/_rels/document.xml.rels`` and references it
    from the run, so the target cannot be read from ``document.xml`` alone.
    """

    try:
        payload = archive.read("word/_rels/document.xml.rels")
    except KeyError:
        return {}
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        return {}
    targets: dict[str, str] = {}
    for relation in root.findall(f".//{{{_DOCX_RELATIONSHIP_NAMESPACE}}}Relationship"):
        if str(relation.get("Type") or "").endswith("/hyperlink"):
            relation_id = str(relation.get("Id") or "").strip()
            target = str(relation.get("Target") or "").strip()
            if relation_id and target:
                targets[relation_id] = target
    return targets


def _docx_attribute(node: ET.Element, local_name: str, namespaces: Mapping[str, str]) -> str:
    """Read an attribute by local name, accepting the prefixed or namespaced form."""

    value = node.get(f"{{{namespaces['w']}}}{local_name}")
    if value is None:
        value = node.get(local_name)
    return str(value if value is not None else "").strip()


def _docx_int_attribute(node: ET.Element, local_name: str, namespaces: Mapping[str, str]) -> int:
    raw = _docx_attribute(node, local_name, namespaces)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _docx_run_is_enabled(
    run: ET.Element, *, local_name: str, namespaces: Mapping[str, str]
) -> bool:
    """Whether a toggle property is on (present without ``w:val="0"/"false"``)."""

    node = run.find(f"./w:rPr/w:{local_name}", namespaces)
    if node is None:
        return False
    raw = _docx_attribute(node, "val", namespaces).lower()
    return raw not in {"0", "false", "off"}


def _docx_run_format(
    run: ET.Element,
    *,
    namespaces: Mapping[str, str],
    hyperlinks: Mapping[str, str],
) -> dict[str, Any]:
    """Inline formatting that changes how the text must be read or rendered.

    Plain runs produce nothing: emitting unchecked formatting for every run would
    bloat the artifact without adding information.
    """

    fmt: dict[str, Any] = {}
    style_node = run.find("./w:rPr/w:rStyle", namespaces)
    style = _docx_attribute(style_node, "val", namespaces) if style_node is not None else ""
    # Word applies character emphasis through these style names by convention.
    style_lower = style.lower()
    if _docx_run_is_enabled(run, local_name="b", namespaces=namespaces) or "strong" in style_lower:
        fmt["bold"] = True
    if _docx_run_is_enabled(run, local_name="i", namespaces=namespaces) or "emphasis" in style_lower:
        fmt["italic"] = True
    if _docx_run_is_enabled(run, local_name="u", namespaces=namespaces):
        fmt["underline"] = True
    vertical = run.find("./w:rPr/w:vertAlign", namespaces)
    if vertical is not None:
        value = _docx_attribute(vertical, "val", namespaces).lower()
        if value in {"superscript", "subscript"}:
            fmt["vertical_align"] = value
    link_key = run.get(f"{{{namespaces['w']}}}hyperlink") or run.get("hyperlink")
    if link_key and str(link_key) in hyperlinks:
        fmt["link"] = hyperlinks[str(link_key)]
    return fmt


def _docx_paragraph_runs(
    paragraph: ET.Element,
    *,
    namespaces: Mapping[str, str],
    hyperlinks: Mapping[str, str],
) -> tuple[str, tuple[dict[str, Any], ...]]:
    """Plain text of a paragraph plus its *formatted* fragments.

    Only fragments carrying meaningful formatting are returned, so an ordinary
    paragraph yields an empty run list and the text is the single source of truth.
    """

    text_parts: list[str] = []
    runs: list[dict[str, Any]] = []

    def _walk(node: ET.Element, inherited_link: str = "") -> None:
        for child in list(node):
            local_name = _xml_local_name(child.tag)
            if local_name == "r":
                run_text: list[str] = []
                for inner in child.iter():
                    inner_name = _xml_local_name(inner.tag)
                    if inner_name == "t" and inner.text:
                        run_text.append(inner.text)
                    elif inner_name == "tab":
                        run_text.append(" ")
                    elif inner_name in {"br", "cr"}:
                        run_text.append("\n")
                # Keep spaces at run boundaries.  Word commonly stores a space
                # at the end of the bold/link run immediately before a plain
                # run; stripping each run independently turns "Part number"
                # into "Partnumber" when formatted fragments are concatenated.
                fragment = re.sub(r"[ \t\u3000]+", " ", "".join(run_text))
                if not fragment:
                    continue
                text_parts.append(fragment)
                fmt = _docx_run_format(child, namespaces=namespaces, hyperlinks=hyperlinks)
                if inherited_link:
                    fmt.setdefault("link", inherited_link)
                if fmt:
                    runs.append({"text": fragment, **fmt})
                continue
            if local_name == "hyperlink":
                link_id = (
                    child.get(f"{{{namespaces['r']}}}id")
                    if "r" in namespaces
                    else None
                ) or child.get("id") or ""
                target = hyperlinks.get(str(link_id), inherited_link)
                _walk(child, target)
                continue
            _walk(child, inherited_link)

    _walk(paragraph)
    return "".join(text_parts).strip(), tuple(runs)


def _docx_table_grid(
    table: ET.Element,
    *,
    namespaces: Mapping[str, str],
    hyperlinks: Mapping[str, str] | None = None,
) -> TableGrid:
    """Read a Word table onto its real grid, preserving merges and inline format.

    ``gridSpan`` widens a cell and ``vMerge`` continues the cell above, so the
    cells must be placed by column instead of appended in document order;
    appending them loses both the merge and the column each value belongs to.
    """

    links = hyperlinks or {}
    #: Column index -> the cell that opened the vertical merge still running there.
    pending_row_spans: dict[int, GridCell] = {}
    grid: list[GridCell] = []
    declared_row_widths: dict[int, int] = {}
    row_count = 0
    column_count = 0

    def _replace_origin(origin: GridCell, row_span: int) -> GridCell:
        updated = replace(origin, row_span=row_span)
        for index, cell in enumerate(grid):
            if cell is origin:
                grid[index] = updated
                break
        return updated

    for row_index, row in enumerate(table.findall("./w:tr", namespaces)):
        raw_cells = row.findall("./w:tc", namespaces)
        if not raw_cells:
            continue
        col_index = 0
        row_has_content = False
        for cell in raw_cells:
            properties = cell.find("./w:tcPr", namespaces)
            col_span = 1
            vertical_merge = ""
            if properties is not None:
                span_node = properties.find("./w:gridSpan", namespaces)
                if span_node is not None:
                    col_span = max(1, _docx_int_attribute(span_node, "val", namespaces) or 1)
                merge_node = properties.find("./w:vMerge", namespaces)
                if merge_node is not None:
                    vertical_merge = (
                        _docx_attribute(merge_node, "val", namespaces).lower() or "continue"
                    )

            paragraph_texts: list[str] = []
            cell_runs: list[dict[str, Any]] = []
            for paragraph in cell.findall("./w:p", namespaces):
                paragraph_text, runs = _docx_paragraph_runs(
                    paragraph, namespaces=namespaces, hyperlinks=links
                )
                if paragraph_text:
                    paragraph_texts.append(paragraph_text)
                cell_runs.extend(runs)
            text = "\n".join(paragraph_texts).strip()

            if vertical_merge == "continue":
                origin = pending_row_spans.get(col_index)
                if origin is not None:
                    # The value belongs to the origin cell above; this position
                    # only carries the merge continuation.
                    merged = _replace_origin(origin, origin.row_span + 1)
                    pending_row_spans[col_index] = merged
                    for offset in range(col_span):
                        grid.append(
                            GridCell(
                                row_index=row_index,
                                col_index=col_index + offset,
                                continuation=True,
                                origin_row=merged.row_index,
                                origin_col=merged.col_index,
                            )
                        )
                    row_has_content = True
                    col_index += col_span
                    continue
                # A continuation without an origin is malformed; keep the text.
                vertical_merge = ""

            if text:
                row_has_content = True
            is_row_span = vertical_merge == "restart"
            placed = GridCell(
                row_index=row_index,
                col_index=col_index,
                text=text,
                col_span=col_span,
                origin_row=row_index,
                origin_col=col_index,
                runs=tuple(cell_runs),
            )
            grid.append(placed)
            if is_row_span:
                pending_row_spans[col_index] = placed
            else:
                pending_row_spans.pop(col_index, None)
            for offset in range(1, col_span):
                grid.append(
                    GridCell(
                        row_index=row_index,
                        col_index=col_index + offset,
                        continuation=True,
                        origin_row=row_index,
                        origin_col=col_index,
                    )
                )
            col_index += col_span
        if row_has_content:
            row_count += 1
            column_count = max(column_count, col_index)
        declared_row_widths[row_index] = col_index

    if not grid:
        return TableGrid()
    # A row that carried only merge continuations still occupies a grid row.
    row_count = max(row_count, max(cell.row_index for cell in grid) + 1)
    column_count = max(column_count, max(cell.col_index for cell in grid) + 1)
    return TableGrid(
        cells=tuple(grid),
        row_count=row_count,
        column_count=column_count,
        declared_row_widths=tuple(
            declared_row_widths.get(index, 0) for index in range(row_count)
        ),
    )


def _classify_docx_table(
    cells: Sequence[Sequence[str]],
    *,
    state: _DocxParseState,
) -> tuple[str, str, str, str | None, list[list[str]]]:
    flattened = "\n".join(
        _normalize_inline_whitespace(cell)
        for row in cells
        for cell in row
        if _normalize_inline_whitespace(cell)
    )
    cell_roles: list[list[str]] = []
    non_empty_roles: set[str] = set()
    logical_page_labels: list[str] = []
    for row in cells:
        row_roles: list[str] = []
        for cell in row:
            normalized = _normalize_inline_whitespace(cell)
            role = _classify_docx_noise(normalized) or SemanticRole.PARAGRAPH.value
            row_roles.append(role)
            if normalized:
                non_empty_roles.add(role)
            label = _docx_extract_page_label(normalized)
            if label:
                logical_page_labels.append(label)
        cell_roles.append(row_roles)

    table_type = "general_table"
    semantic_role = SemanticRole.TABLE.value
    page_type = "body" if state.body_started else "front_matter"
    if _DOCX_LEP_HEADING_PATTERN.search(flattened) or state.last_heading_role == SemanticRole.FRONT_MATTER.value and state.last_heading_text and _DOCX_LEP_HEADING_PATTERN.search(state.last_heading_text):
        semantic_role = SemanticRole.LEP_ENTRY.value
        table_type = "effective_page_list"
        page_type = "front_matter"
    elif _DOCX_REVISION_HEADING_PATTERN.search(flattened) or state.last_heading_text and _DOCX_REVISION_HEADING_PATTERN.search(state.last_heading_text):
        semantic_role = SemanticRole.REVISION_RECORD.value
        table_type = "revision_record"
        page_type = "front_matter"
    elif _DOCX_DISTRIBUTION_HEADING_PATTERN.search(flattened) or state.last_heading_text and _DOCX_DISTRIBUTION_HEADING_PATTERN.search(state.last_heading_text):
        semantic_role = SemanticRole.DISTRIBUTION_LIST.value
        page_type = "front_matter"
        if re.search(r"放行人员", flattened):
            table_type = "release_personnel_list"
        elif re.search(r"外委单位", flattened):
            table_type = "outsourced_vendor_list"
        else:
            table_type = "distribution_list"
    elif state.last_heading_role == SemanticRole.APPENDIX.value:
        semantic_role = SemanticRole.APPENDIX.value
        page_type = "appendix"
        table_type = "appendix_table"
    elif non_empty_roles and non_empty_roles.issubset(_DOCX_NOISE_ROLES):
        semantic_role = SemanticRole.PARSE_ARTIFACT.value
        page_type = "front_matter" if not state.body_started else "body"
        table_type = "artifact_table"

    logical_page_label = logical_page_labels[0] if logical_page_labels else None
    return semantic_role, table_type, page_type, logical_page_label, cell_roles


def _classify_ocr_error(exc: Exception) -> str:
    if isinstance(exc, OcrConfigurationError):
        return "provider_configuration_error"
    if isinstance(exc, OcrRequestError):
        return "provider_request_failed"
    if isinstance(exc, RuntimeError):
        return "provider_unavailable"
    return "provider_execution_failed"


class DocxParser(ParserAdapter):
    name = "docx-native"

    def __init__(self, *, media_types: Sequence[str], extensions: Sequence[str]) -> None:
        self._media_types = {item.lower() for item in media_types}
        self._extensions = {item.lower() for item in extensions}

    def supports(self, *, media_type: str | None, suffix: str) -> bool:
        normalized_type = (media_type or "").lower()
        normalized_suffix = suffix.lower()
        return normalized_type in self._media_types or normalized_suffix in self._extensions

    def parse(self, request: ParseRequest) -> Sequence[Block]:
        document_path = Path(request.file_path)
        with zipfile.ZipFile(document_path) as archive:
            document_xml = archive.read("word/document.xml")
            hyperlinks = _docx_hyperlink_targets(archive)

        root = ET.fromstring(document_xml)
        namespaces = {
            "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
            "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
        }
        body = root.find("./w:body", namespaces)
        blocks: list[Block] = [
            Block(
                block_id=f"{request.doc_id}-title",
                doc_id=request.doc_id,
                type=BlockType.TITLE,
                content=source_title(request),
                metadata=_provider_metadata({
                    "page": 1,
                    "page_type": "body",
                    "kind": BlockType.TITLE.value,
                    "semantic_role": SemanticRole.TITLE.value,
                }, parser_name=self.name),
            )
        ]
        if body is None:
            return tuple(blocks)

        state = _DocxParseState()
        position = 1
        logical_page_index = 1
        for child in list(body):
            local_name = _xml_local_name(child.tag)
            if local_name == "p":
                info = _docx_paragraph_info(child, namespaces=namespaces)
                # Advance logical page on explicit page/column breaks or
                # top-level headings (outline level 1 or 2).
                if info.has_page_break:
                    logical_page_index += 1
                elif (
                    info.outline_level is not None
                    and info.outline_level <= 2
                    and logical_page_index > 1
                ):
                    logical_page_index += 1
                if not info.text:
                    continue
                classified = _classify_docx_paragraph(info, state=state)
                if not classified.content:
                    continue
                metadata = _provider_metadata({
                    "page": 1,
                    "logical_page": logical_page_index,
                    "page_type": classified.page_type,
                    "position": position,
                    "semantic_role": classified.semantic_role,
                    "kind": classified.kind or classified.block_type.value,
                }, parser_name=self.name)
                if classified.normalized_title:
                    metadata["normalized_title"] = classified.normalized_title
                if classified.logical_page_label:
                    metadata["logical_page_label"] = classified.logical_page_label
                if classified.heading_level is not None:
                    metadata["heading_level"] = int(classified.heading_level)
                if classified.block_type == BlockType.TITLE and classified.semantic_role in {
                    SemanticRole.FRONT_MATTER.value,
                    SemanticRole.BODY_SECTION.value,
                    SemanticRole.APPENDIX.value,
                }:
                    metadata["is_section_heading"] = True
                    state.last_heading_text = classified.content
                    state.last_heading_role = classified.semantic_role
                    state.last_heading_page_type = classified.page_type
                elif classified.semantic_role not in _DOCX_NOISE_ROLES:
                    state.heading_context_open = False

                blocks.append(
                    Block(
                        block_id=f"{request.doc_id}-p-{position}",
                        doc_id=request.doc_id,
                        type=classified.block_type,
                        content=classified.content,
                        metadata=metadata,
                    )
                )
                position += 1
                continue

            if local_name != "tbl":
                continue

            grid = _docx_table_grid(
                child, namespaces=namespaces, hyperlinks=hyperlinks
            )
            cells = grid.rows()
            if not cells:
                continue
            semantic_role, table_type, page_type, logical_page_label, cell_roles = _classify_docx_table(cells, state=state)
            content = _render_table_markdown(cells)
            if not content:
                continue
            merges = grid.merged_cells()
            metadata = _provider_metadata({
                "page": 1,
                "logical_page": logical_page_index,
                "page_type": page_type,
                "position": position,
                "semantic_role": semantic_role,
                "kind": BlockType.TABLE.value,
                "table_type": table_type,
                # Structured cells are the source of truth for the grid; the flat
                # ``cells`` view and the rendered Markdown are derived from it, so
                # a merged header cannot be guessed differently by two consumers.
                "table_cells": [cell.as_payload() for cell in grid.cells],
                "cells": [list(row) for row in cells],
                "cell_semantic_roles": cell_roles,
                "rows": grid.row_count,
                "cols": grid.column_count,
                # Columns each source row declared: the grid is rectangular, so
                # this is the only place a short row stays visible.
                "source_row_col_counts": list(grid.declared_row_widths),
                "header_rows": 1,
            }, parser_name=self.name)
            merges = grid.merged_cells()
            if merges:
                metadata["merged_cells"] = merges
                metadata["header_values"] = grid.header_values()
            if state.heading_context_open and state.last_heading_text:
                metadata["table_title"] = state.last_heading_text
            if logical_page_label:
                metadata["logical_page_label"] = logical_page_label
            blocks.append(
                Block(
                    block_id=f"{request.doc_id}-p-{position}",
                    doc_id=request.doc_id,
                    type=BlockType.TABLE,
                    content=content,
                    metadata=metadata,
                )
            )
            position += 1
        return tuple(blocks)


class TextParser(ParserAdapter):
    name = "text-native"

    def __init__(self, *, media_types: Sequence[str], extensions: Sequence[str]) -> None:
        self._media_types = {item.lower() for item in media_types}
        self._extensions = {item.lower() for item in extensions}

    def supports(self, *, media_type: str | None, suffix: str) -> bool:
        normalized_type = (media_type or "").lower()
        normalized_suffix = suffix.lower()
        return normalized_type in self._media_types or normalized_suffix in self._extensions

    def parse(self, request: ParseRequest) -> Sequence[Block]:
        text = Path(request.file_path).read_text(encoding="utf-8")
        if Path(request.file_path).suffix.lower() in {".md", ".markdown"} or request.media_type == "text/markdown":
            lines = text.lstrip("\ufeff").splitlines(keepends=True)
            frontmatter_removed = False
            if lines and lines[0].strip() == "---":
                closing = next((i for i in range(1, len(lines)) if lines[i].strip() in {"---", "..."}), None)
                if closing is None:
                    raise ValueError("markdown_frontmatter_unclosed")
                lines = lines[closing + 1:]
                frontmatter_removed = True
            return _build_markdown_provider_blocks(
                request=request, provider_name=self.name, provider_version="markdown-v1",
                page_chunks=[(1, "".join(lines))], detect_tables=True,
                source_kind="markdown_native",
                provider_runtime_metadata={"frontmatter_removed": frontmatter_removed, "page_mapping": "text_document"},
            )
        paragraphs = [item.strip() for item in text.lstrip("\ufeff").split("\n\n") if item.strip()]
        blocks: list[Block] = [
            Block(
                block_id=f"{request.doc_id}-title",
                doc_id=request.doc_id,
                type=BlockType.TITLE,
                content=source_title(request),
                metadata=_provider_metadata({
                    "page": 1,
                    "page_type": "body",
                    "semantic_role": SemanticRole.TITLE.value,
                }, parser_name=self.name),
            )
        ]
        for position, paragraph in enumerate(paragraphs, start=1):
            blocks.append(
                Block(
                    block_id=f"{request.doc_id}-p-{position}",
                    doc_id=request.doc_id,
                    type=BlockType.PARAGRAPH,
                    content=paragraph,
                    metadata=_provider_metadata({
                        "page": 1,
                        "page_type": "body",
                        "position": position,
                        "semantic_role": SemanticRole.PARAGRAPH.value,
                    }, parser_name=self.name),
                )
            )
        return tuple(blocks)


def _build_markdown_provider_blocks(
    *,
    request: ParseRequest,
    provider_name: str,
    provider_version: Any,
    page_chunks: Sequence[tuple[int, str]],
    detect_tables: bool,
    source_kind: str,
    provider_runtime_metadata: Mapping[str, Any] | None = None,
) -> tuple[Block, ...]:
    runtime_metadata = dict(provider_runtime_metadata or {})
    blocks: list[Block] = [
        Block(
            block_id=f"{request.doc_id}-title",
            doc_id=request.doc_id,
            type=BlockType.TITLE,
            content=source_title(request),
            metadata=_provider_metadata({
                "page": 1,
                "page_type": "body",
                "semantic_role": SemanticRole.TITLE.value,
                "source_kind": "file_name",
            }, parser_name=provider_name, provider_id=provider_name, provider_version=provider_version),
        )
    ]
    if runtime_metadata:
        blocks[0].metadata.update(runtime_metadata)
    position = 1
    table_index_by_page: dict[int, int] = {}
    for page_number, markdown in page_chunks:
        for segment in _markdown_segments(markdown, detect_tables=detect_tables):
            block_type = segment["type"]
            metadata: dict[str, Any] = _provider_metadata({
                "page": page_number,
                "page_type": "body",
                "source_kind": source_kind,
                "position": position,
                "page_position": position,
                # No ``confidence`` here: a Markdown conversion does not measure
                # recognition confidence, and writing a constant 1.0 made every
                # consumer treat an unmeasured value as a perfect score.
            }, parser_name=provider_name, provider_id=provider_name, provider_version=provider_version)
            content = str(segment.get("text") or "").strip()
            if block_type == BlockType.TABLE:
                table_index = table_index_by_page.get(page_number, 0) + 1
                table_index_by_page[page_number] = table_index
                cells = _markdown_table_cells(content)
                metadata.update(
                    {
                        "semantic_role": SemanticRole.TABLE.value,
                        "table_index": table_index,
                        "rows": len(cells),
                        "cols": max((len(row) for row in cells), default=0),
                        "cells": cells,
                    }
                )
            elif block_type == BlockType.TITLE:
                metadata.update(
                    {
                        "semantic_role": SemanticRole.BODY_SECTION.value,
                        "heading_level": segment.get("heading_level"),
                    }
                )
            else:
                metadata["semantic_role"] = SemanticRole.PARAGRAPH.value
            blocks.append(
                Block(
                    block_id=f"{request.doc_id}-{provider_name}-{position}",
                    doc_id=request.doc_id,
                    type=block_type,
                    content=content,
                    metadata=metadata,
                )
            )
            position += 1
    return tuple(blocks)


# Keep provider-specific tuning opt-in and explicit.  The default adapter
# behavior remains unchanged; these knobs are exposed so offline comparison
# can test page-level fallback candidates without smuggling arbitrary config
# keys into the third-party call.
_PYMUPDF4LLM_OPTION_KEYS = {
    "write_images",
    "embed_images",
    "ignore_images",
    "ignore_graphics",
    "detect_bg_color",
    "image_path",
    "image_format",
    "image_size_limit",
    "force_text",
    "page_separators",
    "margins",
    "dpi",
    "page_width",
    "page_height",
    "table_strategy",
    "graphics_limit",
    "fontsize_limit",
    "ignore_code",
    "extract_words",
    "show_progress",
    "use_glyphs",
    "ignore_alpha",
}


class DoclingParser(ParserAdapter):
    name = "docling-local"

    _PIPELINE_OPTION_KEYS = {
        "document_timeout",
        "do_ocr",
        "do_table_structure",
        "force_backend_text",
        "generate_page_images",
        "generate_picture_images",
        "generate_parsed_pages",
        "images_scale",
        "ocr_batch_size",
        "layout_batch_size",
        "table_batch_size",
        "queue_max_size",
    }

    def __init__(
        self,
        *,
        media_types: Sequence[str],
        extensions: Sequence[str],
        options: Mapping[str, Any] | None = None,
    ) -> None:
        self._media_types = {item.lower() for item in media_types}
        self._extensions = {item.lower() for item in extensions}
        opts = dict(options or {})
        self._detect_tables = bool(opts.get("detect_tables", True))
        # Constructing a Docling converter can load sizeable layout/parse
        # resources.  Reuse is deliberately opt-in because third-party
        # converter thread-safety is version-dependent; the production route
        # and existing default behavior continue to create an instance per
        # parse.  Candidate profiles that run many page-part retries can turn
        # this on after a bounded warm/cold comparison.
        self._reuse_converter = bool(opts.get("reuse_converter", False))
        self._converter_lock = RLock()
        self._converter: Any | None = None
        self._converter_cls: Any | None = None
        self._converter_provider_version: str | None = None
        self._pipeline_options = {
            key: opts[key]
            for key in self._PIPELINE_OPTION_KEYS
            if key in opts
        }
        self._page_range = _normalize_docling_page_range(opts.get("page_range"))
        self._max_num_pages = _positive_int_or_none(opts.get("max_num_pages"))
        self._max_file_size = _positive_int_or_none(opts.get("max_file_size"))
        self._raises_on_error = bool(opts.get("raises_on_error", True))

    def supports(self, *, media_type: str | None, suffix: str) -> bool:
        normalized_type = (media_type or "").lower()
        normalized_suffix = suffix.lower()
        return normalized_type in self._media_types or normalized_suffix in self._extensions

    def _get_converter(self) -> tuple[Any, str | None, bool]:
        converter_cls, provider_version = _load_docling_document_converter()
        if not self._reuse_converter:
            return (
                _build_docling_converter(
                    converter_cls,
                    pipeline_options=self._pipeline_options,
                ),
                provider_version,
                False,
            )
        with self._converter_lock:
            cache_hit = (
                self._converter is not None
                and self._converter_cls is converter_cls
                and self._converter_provider_version == provider_version
            )
            if (
                not cache_hit
            ):
                self._converter = _build_docling_converter(
                    converter_cls,
                    pipeline_options=self._pipeline_options,
                )
                self._converter_cls = converter_cls
                self._converter_provider_version = provider_version
            return self._converter, self._converter_provider_version, cache_hit

    def parse(self, request: ParseRequest) -> Sequence[Block]:
        converter, provider_version, converter_cache_hit = self._get_converter()
        conversion_result = _docling_convert(
            converter,
            request.file_path,
            page_range=self._page_range,
            max_num_pages=self._max_num_pages,
            max_file_size=self._max_file_size,
            raises_on_error=self._raises_on_error,
        )
        runtime_metadata = {
            "converter_reuse_enabled": self._reuse_converter,
            "converter_cache_hit": converter_cache_hit,
        }
        # Docling hands over a structured document: read the levels, the table grid
        # and the inline runs from it instead of throwing them away through
        # Markdown and guessing the grid back.  A converter (or a test double) that
        # only produces Markdown keeps using the Markdown path below.
        structured_blocks = _build_docling_provider_blocks(
            conversion_result,
            request=request,
            provider_name=self.name,
            provider_version=provider_version,
        )
        if structured_blocks:
            for block in structured_blocks:
                block.metadata.update(runtime_metadata)
            return tuple(structured_blocks)
        page_chunks = _normalize_docling_pages(conversion_result)
        return _build_markdown_provider_blocks(
            request=request,
            provider_name=self.name,
            provider_version=provider_version,
            page_chunks=page_chunks,
            detect_tables=self._detect_tables,
            source_kind="docling_markdown",
            provider_runtime_metadata=runtime_metadata,
        )


class PyMuPdf4LlmParser(ParserAdapter):
    name = "pymupdf4llm-local"

    def __init__(
        self,
        *,
        media_types: Sequence[str],
        extensions: Sequence[str],
        options: Mapping[str, Any] | None = None,
    ) -> None:
        self._media_types = {item.lower() for item in media_types}
        self._extensions = {item.lower() for item in extensions}
        opts = dict(options or {})
        self._page_chunks = bool(opts.get("page_chunks", True))
        self._detect_tables = bool(opts.get("detect_tables", True))
        self._markdown_options = {
            key: opts[key]
            for key in _PYMUPDF4LLM_OPTION_KEYS
            if key in opts
        }

    def supports(self, *, media_type: str | None, suffix: str) -> bool:
        normalized_type = (media_type or "").lower()
        normalized_suffix = suffix.lower()
        return normalized_type in self._media_types or normalized_suffix in self._extensions

    def parse(self, request: ParseRequest) -> Sequence[Block]:
        module = _load_pymupdf4llm()
        provider_version = getattr(module, "__version__", None)
        markdown_result = _pymupdf4llm_to_markdown(
            module,
            request.file_path,
            page_chunks=self._page_chunks,
            options=self._markdown_options,
        )
        page_chunks = _normalize_pymupdf4llm_pages(markdown_result)
        return _build_markdown_provider_blocks(
            request=request,
            provider_name=self.name,
            provider_version=provider_version,
            page_chunks=page_chunks,
            detect_tables=self._detect_tables,
            source_kind="pymupdf4llm_markdown",
        )


class PdfTextParser(ParserAdapter):
    name = "pdf-text"

    def __init__(
        self,
        *,
        media_types: Sequence[str],
        extensions: Sequence[str],
        options: Mapping[str, Any] | None = None,
        ocr_provider_settings: OcrProviderSettings | None = None,
        boundary_refiner: Any = None,
        semantic_refiner: Any = None,
    ) -> None:
        self._media_types = {item.lower() for item in media_types}
        self._extensions = {item.lower() for item in extensions}
        post_process = {}
        if options:
            raw = options.get("post_process")
            if isinstance(raw, Mapping):
                post_process = dict(raw)

        # B3: fidelity_profile coarse knob.  Applies before individual flags.
        # "full_fidelity" – preserve everything, disable noise filters.
        # "balanced"      – default config-driven behaviour (no override).
        # "rag_clean"     – aggressively strip headers/footers and dedup lines.
        _fidelity_profile = str(options.get("fidelity_profile", "balanced") if options else "balanced").lower()
        self._fidelity_profile = _fidelity_profile
        # A3+.1 (opt-in, default False): strip repeated header/footer lines
        # detected via cross-page text similarity. Off by default so the full
        # rendered page content remains visible to downstream consumers; flip
        # ``strip_headers_footers = true`` in parsecore.toml to enable.
        self._strip_hf_enabled = bool(post_process.get("strip_headers_footers", False))
        self._merge_short_enabled = bool(post_process.get("merge_short_blocks", True))
        self._short_block_min_length = int(post_process.get("short_block_min_length", 10))
        self._hf_threshold = float(post_process.get("hf_threshold", 0.5))
        self._hf_head_n = int(post_process.get("hf_head_n", 3))
        self._hf_tail_n = int(post_process.get("hf_tail_n", 3))
        self._hf_min_line_len = int(post_process.get("hf_min_line_len", 4))
        self._split_structural_enabled = bool(
            post_process.get("split_structural_items", True)
        )
        self._structural_min_lines = int(
            post_process.get("structural_min_lines_trigger", 10)
        )
        self._split_inline_structural_enabled = bool(
            post_process.get("split_inline_structural_items", True)
        )
        self._inline_structural_min_length = int(
            post_process.get("inline_structural_min_length_trigger", 120)
        )
        self._split_toc_enabled = bool(
            post_process.get("split_toc_entries", True)
        )
        self._toc_min_entries = int(
            post_process.get("toc_min_entries_trigger", 3)
        )
        self._merge_table_enabled = bool(
            post_process.get("merge_table_continuations", True)
        )
        self._merge_figure_caption_enabled = bool(
            post_process.get("merge_figure_captions", True)
        )
        self._merge_highlights_enabled = bool(
            post_process.get("merge_highlights_entries", True)
        )
        self._merge_cross_page_enabled = bool(
            post_process.get("merge_cross_page_paragraphs", True)
        )
        # A3 dual-channel: use pdfplumber for layout-aware tables + text.
        # Default off so existing pypdf-only behaviour is preserved.
        self._dual_channel_enabled = bool(
            post_process.get("dual_channel", False)
        )
        self._layout_reading_order_enabled = bool(
            post_process.get("layout_reading_order", self._dual_channel_enabled)
        )
        # On-demand OCR of picture regions that carry no text at all (a scanned
        # insert, a photographed plate on an otherwise digital page).  Off by
        # default: reading a picture costs a render plus an engine call, and the
        # text it produces is transcribed, not extracted, so a caller asks for it.
        self._ocr_image_regions_enabled = bool(
            post_process.get("ocr_image_regions", False)
        )
        # A3+.1: run the expensive layout/table/figure pass only on pages
        # that show layout evidence.  This stays opt-in at the library level;
        # the product config enables it for the default PDF route.  Explicit
        # request-level layout/dual-channel overrides force the full pass.
        self._adaptive_dual_channel_enabled = bool(
            post_process.get("adaptive_dual_channel", False)
        )
        self._adaptive_dual_channel_max_page_ratio = float(
            post_process.get("adaptive_dual_channel_max_page_ratio", 0.85)
        )
        self._adaptive_dual_channel_min_pages = int(
            post_process.get("adaptive_dual_channel_min_pages", 8)
        )
        self._adaptive_ocr_cache_fast_path = bool(
            post_process.get("adaptive_ocr_cache_fast_path", True)
        )
        # Small in-process cache for retries/reparses of the same immutable
        # source.  The key includes the tenant, source file fingerprint and
        # all request options (but not the document ID), so duplicate uploads
        # can reuse work safely.  Cache hits rebind block IDs to the current
        # request. Concurrent misses for the same key are coalesced through a
        # single-flight Future. Disabled at library level; enabled in product
        # config.
        self._parse_cache_enabled = bool(post_process.get("parse_cache", False))
        self._parse_cache_max_entries = max(
            0, int(post_process.get("parse_cache_max_entries", 2))
        )
        self._parse_cache: OrderedDict[tuple[Any, ...], tuple[Block, ...]] = OrderedDict()
        self._parse_inflight: dict[tuple[Any, ...], Future[tuple[Block, ...]]] = {}
        self._parse_cache_lock = RLock()
        self._source_fingerprint_cache: OrderedDict[tuple[str, int, int], str] = OrderedDict()
        self._source_fingerprint_cache_max_entries = max(
            4, self._parse_cache_max_entries * 4
        )
        self._dual_table_min_rows = int(
            post_process.get("dual_table_min_rows", 2)
        )
        self._dual_table_min_cols = int(
            post_process.get("dual_table_min_cols", 2)
        )
        # A6: bad-page OCR fallback. Off by default at the library level;
        # enabled in repo config so only obviously broken PDF pages fall back
        # to OCR while healthy digital text pages stay on the native path.
        self._ocr_bad_pages_enabled = bool(post_process.get("ocr_bad_pages", False))
        self._header_evidence = post_process.get("header_evidence") is True
        self._page_evidence = post_process.get("page_evidence") is True
        self._ocr_bad_page_min_cid_tokens = int(
            post_process.get("ocr_bad_page_min_cid_tokens", 5)
        )
        self._ocr_bad_page_min_cid_char_ratio = float(
            post_process.get("ocr_bad_page_min_cid_char_ratio", 0.12)
        )
        self._ocr_render_resolution = int(post_process.get("ocr_render_resolution", 144))
        self._ocr_confidence_threshold = float(
            post_process.get("ocr_confidence_threshold", 0.5)
        )
        self._ocr_merge_line_gap_ratio = float(
            post_process.get("ocr_merge_line_gap_ratio", 1.6)
        )
        self._ocr_provider_settings = (
            ocr_provider_settings or _DEFAULT_OCR_PROVIDER_SETTINGS
        )
        self._ocr_parser: ImageOcrParser | None = None
        # A4 LLM hookup: optional boundary refiner invoked on low-confidence
        # paragraphs only. None == feature disabled (default).
        self._boundary_refiner = boundary_refiner
        # Vector hookup: optional semantic refiner injected by host product.
        # ParseCore never loads vector models itself; the host owns model
        # lifecycle and credentials.  When provided, the refiner exposes
        # ``similarity(left, right) -> float`` and is consulted before LLM
        # boundary repair to merge/split adjacent paragraphs cheaply.
        self._semantic_refiner = semantic_refiner
        self._semantic_merge_threshold = float(
            post_process.get("semantic_merge_threshold", 0.86)
        )
        self._semantic_split_threshold = float(
            post_process.get("semantic_split_threshold", 0.35)
        )
        self._llm_min_length = int(
            post_process.get("llm_refine_min_length", 600)
        )
        self._llm_min_markers = int(
            post_process.get("llm_refine_min_markers", 2)
        )
        # C2: page-level OCR cache.  Enabled by default when ocr_bad_pages is
        # active; can be opted out via ``ocr_cache = false`` in post_process.
        _ocr_cache_enabled = bool(post_process.get("ocr_cache", self._ocr_bad_pages_enabled))
        _ocr_cache_ttl = int(post_process.get("ocr_cache_ttl_days", 7)) * 86400
        # ``PageOcrCache(cache_dir=None)`` selects its default on-disk cache;
        # use an explicitly disabled instance for a configured opt-out.  Keep
        # it on the parser so a request can also bypass OCR cache reads and
        # writes without mutating the shared/default cache.
        self._disabled_ocr_cache = PageOcrCache(cache_dir="", ttl_seconds=0)
        self._ocr_cache: PageOcrCache = (
            get_default_cache()
            if _ocr_cache_enabled
            else self._disabled_ocr_cache
        )
        # B3 override: apply fidelity_profile coarse flags after all individual
        # flag reads so it acts as a final override when explicitly set.
        if _fidelity_profile == "rag_clean":
            self._strip_hf_enabled = True
            self._merge_short_enabled = True
        elif _fidelity_profile == "full_fidelity":
            self._strip_hf_enabled = False
            self._merge_short_enabled = False
            self._split_structural_enabled = False
            self._split_inline_structural_enabled = False
            self._split_toc_enabled = False
            self._merge_table_enabled = False
            self._merge_figure_caption_enabled = False
            self._merge_highlights_enabled = False
            self._merge_cross_page_enabled = False

    def supports(self, *, media_type: str | None, suffix: str) -> bool:
        normalized_type = (media_type or "").lower()
        normalized_suffix = suffix.lower()
        return normalized_type in self._media_types or normalized_suffix in self._extensions

    def _source_file_fingerprint(
        self,
        source_path: str,
        stat: Any,
    ) -> str | None:
        """Hash bytes before reusing parsed content, with bounded read memory.

        Size/mtime can remain identical after a replacement (including coarse
        filesystem clocks); they cannot establish that source bytes are equal.
        """
        try:
            digest = hashlib.sha256()
            with Path(source_path).open("rb") as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(chunk)
            fingerprint = digest.hexdigest()
        except OSError:
            return None
        return fingerprint

    def _parse_cache_key(self, request: ParseRequest) -> tuple[Any, ...] | None:
        if (
            not self._parse_cache_enabled
            or self._parse_cache_max_entries <= 0
            or _resolve_request_parse_cache(request) is False
        ):
            return None
        try:
            source_path = str(Path(request.file_path).resolve())
            stat = Path(source_path).stat()
        except OSError:
            return None
        source_fingerprint = self._source_file_fingerprint(source_path, stat)
        if source_fingerprint is None:
            return None
        options_repr = repr(
            sorted(
                ((str(key), repr(value)) for key, value in request.options.items()),
                key=lambda item: item[0],
            )
        )
        return (
            str(request.tenant_id or ""),
            source_fingerprint,
            int(stat.st_size),
            options_repr,
        )

    @staticmethod
    def _rebind_cached_blocks(
        blocks: Sequence[Block],
        request: ParseRequest,
    ) -> tuple[Block, ...]:
        """Bind source-derived cached blocks to the current document request.

        The parser's block IDs are deterministic descendants of the document
        ID (for example ``<doc>-p-12``).  Cache entries intentionally omit the
        document ID so an identical source can be reparsed under a new task;
        clone metadata as well so callers cannot mutate the cached template.
        """
        if not blocks:
            return tuple()
        source_doc_ids = {
            str(block.doc_id)
            for block in blocks
            if str(block.doc_id)
        }
        source_doc_id = next(iter(source_doc_ids), "")
        current_doc_id = str(request.doc_id)
        source_prefix = f"{source_doc_id}-" if source_doc_id else ""
        id_mapping: dict[str, str] = {}
        for block in blocks:
            old_block_id = str(block.block_id)
            new_block_id = old_block_id
            if source_prefix and old_block_id.startswith(source_prefix):
                new_block_id = f"{current_doc_id}{old_block_id[len(source_doc_id):]}"
            id_mapping[old_block_id] = new_block_id

        def _rebind_block_id(value: Any) -> str:
            normalized = str(value)
            if source_prefix and normalized.startswith(source_prefix):
                return f"{current_doc_id}{normalized[len(source_doc_id):]}"
            return id_mapping.get(normalized, normalized)

        rebound: list[Block] = []
        for block in blocks:
            block_id = _rebind_block_id(block.block_id)
            metadata = dict(block.metadata or {})
            merged_block_ids = metadata.get("merged_block_ids")
            if isinstance(merged_block_ids, (list, tuple)):
                metadata["merged_block_ids"] = [
                    _rebind_block_id(item) for item in merged_block_ids
                ]
            rebound.append(
                Block(
                    block_id=block_id,
                    doc_id=current_doc_id,
                    type=block.type,
                    content=block.content,
                    metadata=metadata,
                )
            )
        return tuple(rebound)

    def _get_cached_blocks(self, request: ParseRequest) -> tuple[Block, ...] | None:
        key = self._parse_cache_key(request)
        if key is None:
            return None
        with self._parse_cache_lock:
            blocks = self._parse_cache.pop(key, None)
            if blocks is not None:
                self._parse_cache[key] = blocks
            return blocks

    def _store_cached_blocks(
        self,
        request: ParseRequest,
        blocks: Sequence[Block],
    ) -> None:
        key = self._parse_cache_key(request)
        if key is None:
            return
        cached = tuple(blocks)
        with self._parse_cache_lock:
            self._parse_cache[key] = cached
            self._parse_cache.move_to_end(key)
            while len(self._parse_cache) > self._parse_cache_max_entries:
                self._parse_cache.popitem(last=False)

    def _acquire_parse_flight(
        self,
        key: tuple[Any, ...],
    ) -> tuple[Future[tuple[Block, ...]], bool]:
        """Return a shared future and whether this caller owns the parse."""
        with self._parse_cache_lock:
            flight = self._parse_inflight.get(key)
            if flight is not None:
                return flight, False
            flight = Future()
            self._parse_inflight[key] = flight
            return flight, True

    def _finish_parse_flight(
        self,
        key: tuple[Any, ...],
        flight: Future[tuple[Block, ...]],
        *,
        result: Sequence[Block] | None = None,
        error: BaseException | None = None,
    ) -> None:
        """Publish one parse result/error and release the source flight."""
        with self._parse_cache_lock:
            if self._parse_inflight.get(key) is not flight:
                return
            if error is not None:
                flight.set_exception(error)
            else:
                flight.set_result(tuple(result or ()))
            self._parse_inflight.pop(key, None)

    @staticmethod
    def _annotate_parse_cache_state(
        blocks: Sequence[Block],
        *,
        hit: bool,
        enabled: bool = True,
    ) -> tuple[Block, ...]:
        """Attach cold/warm parse-cache telemetry without polluting the cache.

        Cached templates are deliberately kept request-agnostic.  The
        annotation is added only to the blocks returned to the current caller,
        so a later request can receive its own ``cold``/``warm`` observation
        while block IDs and document IDs remain safely rebound.
        """
        if not blocks:
            return tuple()
        result = list(blocks)
        first = result[0]
        metadata = dict(first.metadata or {})
        metadata.update(
            {
                "parse_cache_enabled": bool(enabled),
                "parse_cache_hit": bool(enabled and hit),
                "parse_cache_state": "warm" if enabled and hit else "cold" if enabled else "disabled",
            }
        )
        result[0] = replace(first, metadata=metadata)
        return tuple(result)

    def _ensure_pdf_ocr_engine(self) -> tuple[Any | None, str | None, float]:
        started = time.monotonic()
        if self._ocr_parser is None:
            self._ocr_parser = ImageOcrParser(
                media_types=["image/png", "image/jpeg"],
                extensions=[".png", ".jpg", ".jpeg"],
                options={"confidence_threshold": self._ocr_confidence_threshold},
                ocr_provider_settings=self._ocr_provider_settings,
            )
        try:
            return self._ocr_parser._ensure_engine(), None, round(time.monotonic() - started, 6)
        except Exception as exc:
            return None, _classify_ocr_error(exc), round(time.monotonic() - started, 6)

    def _recover_pdf_table_cells(
        self, page: Any, table: _PdfTable, boxes: list[Any], page_number: int, table_index: int,
        document: Any = None,
    ) -> None:
        """Replace broken text only inside its own native cell, retaining empty slots."""
        targets = []
        for row, (values, bounds) in enumerate(zip(table.cells, boxes, strict=True)):
            for col, (value, box) in enumerate(zip(values, bounds, strict=True)):
                if not box or not _garbled_table_cell(value):
                    continue
                normalized, mappings = _normalize_pdf_symbol_text(page, value, bbox=box)
                if mappings and not _garbled_table_cell(normalized):
                    values[col] = normalized
                    continue
                targets.append((row, col, box))
        if not targets:
            return

        engine, error, _ = self._ensure_pdf_ocr_engine()
        image = None
        if engine is not None:
            try:
                # Render once per damaged table, not once per cell.
                image = page.crop(table.bbox).to_image(
                    resolution=max(180, self._ocr_render_resolution)
                ).original.convert("RGB")
            except Exception:
                error = "ocr_render_failed"
        x0, top, x1, bottom = table.bbox
        high_res = None
        render_attempted = False
        for row, col, box in targets:
            records = []
            timings = _OcrStageTimings()
            reason = error
            left, y0, right, y1 = box
            if image is not None and x0 <= left < right <= x1 and top <= y0 < y1 <= bottom:
                sx, sy = image.width / (x1 - x0), image.height / (bottom - top)
                pixels = (round((left - x0) * sx), round((y0 - top) * sy),
                          round((right - x0) * sx), round((y1 - top) * sy))
                if pixels[2] > pixels[0] and pixels[3] > pixels[1]:
                    _, reason = _ocr_stage_lines_from_image(
                        image.crop(pixels), page=page, engine=engine,
                        confidence_threshold=self._ocr_confidence_threshold, column_count_hint=1,
                        merge_line_gap_ratio=self._ocr_merge_line_gap_ratio, timings=timings,
                        origin=(left, y0), source_width=right - left, source_height=y1 - y0,
                        table_cell=True,
                    )
                    records = timings.ocr_lines
            text = " ".join(line["text"] for line in records)
            if not text or _garbled_table_cell(text):
                table.cells[row][col] = ""
                evidence = {
                    "row_index": row, "col_index": col, "bbox": box,
                    "reason": reason or ("garbled_ocr_text" if text else "empty_ocr_text"),
                }
                if (
                    isinstance(engine, RapidOcrEngineAdapter) and image is not None
                    and 0 <= left < right <= page.width and 0 <= y0 < y1 <= page.height
                    and tuple(page.bbox) == (0, 0, page.width, page.height)
                    and tuple(page.cropbox or page.bbox) == tuple(page.bbox)
                    and page.width * page.height * 25 <= 16_000_000
                ):
                    try:
                        if not render_attempted:
                            render_attempted = True
                            high_res = page.to_image(resolution=360).original
                        if high_res is not None:
                            sx, sy = high_res.width / page.width, high_res.height / page.height
                            bounds = (round(left * sx), round(y0 * sy),
                                      round(right * sx), round(y1 * sy))
                            crop = high_res.crop(bounds)
                            evidence.update(inspect_cell(crop, engine.text_recognizer, self._ocr_confidence_threshold))
                            corroborate_cell(evidence, crop, second_reader(engine), self._ocr_confidence_threshold)
                    except Exception:
                        evidence["status"] = "cell_recheck_failed"
                if evidence.get("status") == "visually_empty":
                    table.visual_blanks.append(evidence)
                else:
                    table.unresolved_cells.append(evidence)
                continue
            table.cells[row][col] = text
            if timings.cell_original_reading is not None:
                table.unresolved_cells.append({
                    "row_index": row, "col_index": col, "bbox": box,
                    "status": "numeric_order_changed", "reason": "ocr_cell_word_order",
                    "original": timings.cell_original_reading, "candidate": text,
                })
                if isinstance(engine, RapidOcrEngineAdapter):
                    table.cells[row][col] = corroborate_numeric_order(
                        document, page, table.unresolved_cells[-1], records, second_reader(engine),
                        self._ocr_confidence_threshold,
                    )
            for line in records:
                table.ocr_lines.append(dict(
                    line, page_number=page_number, row_index=row, col_index=col,
                    line_id=f"p{page_number}:t{table_index}:r{row}c{col}:" + line["line_id"],
                ))

    def _review_ocr_body(self, document, page, table_bboxes, text, timings):
        if not self._ocr_parser or document is None or not getattr(timings, "ocr_lines", None):
            return text
        engine, _, _ = self._ensure_pdf_ocr_engine()
        if not isinstance(engine, RapidOcrEngineAdapter):
            return text
        started = time.monotonic()
        secondary = second_reader(engine)
        review_numeric_lines(
            page, timings.ocr_lines, getattr(engine, "text_recognizer", None),
            self._ocr_confidence_threshold, document=document, secondary=secondary,
        )
        text = _apply_verified_numbers(text, timings.ocr_lines)
        failures = timings.ocr_region_failures
        missed = [v for v in failures if v.get("region_reason") == "missed_ocr_line"]

        def reconcile(issues):
            nonlocal text
            if not issues:
                return
            pending = list(issues)
            evidence, recovered = recover_missing_lines(
                page, pending, timings.ocr_lines, engine, self._ocr_confidence_threshold,
                table_bboxes=table_bboxes, document=document, secondary=secondary,
            )
            if not recovered:
                return
            result = _insert_gap_lines(text, timings.ocr_lines, recovered)
            if result is None:
                return
            text, timings.ocr_lines = result
            timings.ocr_region_evidence.extend(evidence)
            failures[:] = [v for v in failures if v not in issues or v in pending]

        reconcile(missed)
        extra = find_unread_rows(document, page, timings.ocr_lines, failures, table_bboxes)
        failures.extend(extra)
        # Keep dense or ambiguous regions visible even beyond the re-read budget.
        for issue in extra[:4]:
            read_trace_candidate(document[page.page_number - 1], issue, engine, secondary,
                                 self._ocr_confidence_threshold)
        candidates = [v for v in extra if v.get("line_detail") == "context_unconfirmed"]
        for issue in candidates[:2]:
            issue.pop("line_detail")
            reconcile([issue])
            if issue in failures:
                issue.setdefault("line_detail", "context_unconfirmed")
        timings.total_elapsed_s += time.monotonic() - started
        return text

    def _preserve_native_script(self, document, page, text, table_bboxes=(), *, separate_images=False):
        if not text or _ocr_fallback_reason_for_page(
            text, min_cid_tokens=self._ocr_bad_page_min_cid_tokens,
            min_cid_char_ratio=self._ocr_bad_page_min_cid_char_ratio,
        ) != "script_distribution_anomaly":
            return False
        if any(_line_is_unusable(row, min_cid_tokens=1, min_cid_char_ratio=0.0)
               for row in _native_page_lines(page, table_bboxes=table_bboxes)):
            return False
        if table_bboxes:
            # Validate all glyphs including the grid, but retain only the body.
            # Table cells still go through their own checks.
            try:
                if text != _extract_text_excluding_bboxes(page, table_bboxes):
                    return False
                text = page.extract_text()
            except Exception:
                return False
        return corroborated_native_page(document, page, text, separate_images=separate_images)

    def _maybe_recover_page_with_ocr(
        self,
        page: Any,
        table_bboxes: Sequence[tuple[float, float, float, float]],
        column_count_hint: int,
        extracted_text: str | None,
        *,
        force_full_page: bool = False,
    ) -> tuple[str | None, str | None, str | None, _OcrStageTimings]:
        timings = _OcrStageTimings()
        reason = (
            "forced_full_page"
            if force_full_page
            else _ocr_fallback_reason_for_page(
                extracted_text or "",
                min_cid_tokens=self._ocr_bad_page_min_cid_tokens,
                min_cid_char_ratio=self._ocr_bad_page_min_cid_char_ratio,
            )
        )
        # A pure image page has no CID/garble tokens for the normal detector
        # to match.  When pdfplumber confirms that the page carries an image,
        # treat empty native text as an explicit OCR candidate instead of
        # failing the whole document with ``No extractable text found``.
        if reason in {None, "empty_text"} and not str(extracted_text or "").strip():
            try:
                has_page_image = bool(getattr(page, "images", ()) or ())
            except Exception:
                has_page_image = False
            if has_page_image:
                reason = "native_text_empty"
            elif force_full_page:
                # Some scan producers encode the full-page raster in a form
                # that pdfplumber does not expose through ``page.images``.
                # An explicit force-OCR request must therefore render every
                # empty-text page instead of trusting image-object metadata.
                reason = "forced_full_page"
            else:
                # A truly blank/vector-only page has nothing for the image
                # OCR engine to read.  Avoid paying the OCR startup/render
                # cost for those pages while preserving the explicit
                # ``native_text_empty`` path for image-only scans.
                return None, None, None, timings
        native_lines = _native_page_lines(page, table_bboxes=table_bboxes)
        # Only the lines that cannot be trusted, and never for an explicit
        # full-page OCR request: that one asks for the whole page.
        targets: list[_PageTextLine] = []
        regions: list[tuple[float, float, float, float]] = []
        image_regions: list[tuple[float, float, float, float]] = []
        try:
            page_width = float(getattr(page, "width", 0.0) or 0.0)
            page_height = float(getattr(page, "height", 0.0) or 0.0)
        except (TypeError, ValueError):
            page_width = page_height = 0.0
        if not force_full_page:
            targets = [
                line for line in native_lines
                if not _is_verified_pdf_symbol_line(page, line)
                and _line_is_unusable(
                    line,
                    min_cid_tokens=self._ocr_bad_page_min_cid_tokens,
                    min_cid_char_ratio=self._ocr_bad_page_min_cid_char_ratio,
                )
            ]
            regions = _ocr_enhancement_regions(
                lines=targets,
                table_bboxes=table_bboxes,
                page_width=page_width,
                page_height=page_height,
            )
            if self._ocr_image_regions_enabled:
                image_regions = _image_ocr_regions(
                    page=page,
                    native_lines=native_lines,
                    table_bboxes=table_bboxes,
                    page_width=page_width,
                    page_height=page_height,
                )
        retry_whole_page = False
        if regions or image_regions:
            visible_regions = _visible_ocr_regions(page, regions)
            # A bad text layer can place its glyphs outside the rendered page.
            # Only retry empty crops if the page itself already qualified for OCR.
            retry_whole_page = reason is not None and visible_regions != regions
            regions = visible_regions
            image_regions = _visible_ocr_regions(page, image_regions)
        if reason is None and not regions and not image_regions:
            # A sparse layer may never reach either CID density threshold.
            if not (
                "(cid:" in (extracted_text or "")
                and self._ocr_provider_settings.provider.lower() in {
                    "rapidocr", "rapidocr-onnxruntime", "rapidocr_onnxruntime",
                }
                and has_offpage_cid_lines(page, native_lines)
            ):
                return None, None, None, timings
            reason = "offpage_cid"
        if reason is None:
            # The page as a whole reads fine; only some lines do not -- or only a
            # picture needs reading.  Saying which keeps the reason auditable
            # instead of looking like a page-level fallback that was not needed.
            reason = "mixed_page_regions" if regions else "image_regions"
        attempt_started = time.monotonic()
        engine, engine_error_reason, timings.engine_init_elapsed_s = self._ensure_pdf_ocr_engine()
        if engine is None:
            timings.total_elapsed_s = round(time.monotonic() - attempt_started, 6)
            return None, reason, engine_error_reason or "provider_unavailable", timings
        def check_conflicts() -> None:
            if isinstance(engine, RapidOcrEngineAdapter) and callable(getattr(engine, "text_recognizer", None)):
                mark_body_conflicts(page, timings.ocr_lines, engine.text_recognizer, self._ocr_confidence_threshold)
                timings.total_elapsed_s = round(time.monotonic() - attempt_started, 6)

        # Do not trust crops from a displaced text layer. Keep this local:
        # a remote region provider must not receive a whole page unexpectedly.
        displaced = None
        if ((regions and reason == "cid_dense") or reason == "offpage_cid") and isinstance(
            engine, RapidOcrEngineAdapter
        ):
            started = time.monotonic()
            displaced = _displaced_cid_layer(page, native_lines, self._ocr_render_resolution)
            timings.render_elapsed_s += time.monotonic() - started
        if displaced is None and reason == "offpage_cid":
            return None, None, None, timings
        if displaced is None and (regions or image_regions):
            merged_lines, region_failure = _enhance_page_regions(
                page=page,
                engine=engine,
                regions=[*regions, *image_regions],
                native_lines=native_lines,
                target_lines=targets,
                min_cid_tokens=self._ocr_bad_page_min_cid_tokens,
                min_cid_char_ratio=self._ocr_bad_page_min_cid_char_ratio,
                resolution=self._ocr_render_resolution,
                confidence_threshold=self._ocr_confidence_threshold,
                merge_line_gap_ratio=self._ocr_merge_line_gap_ratio,
                timings=timings,
                image_regions=image_regions,
            )
            timings.total_elapsed_s = round(time.monotonic() - attempt_started, 6)
            if merged_lines is not None:
                merged_lines, _line_symbol_mappings = _normalize_pdf_symbol_line_records(
                    page,
                    merged_lines,
                )
                timings.ocr_lines = merged_lines
                check_conflicts()
                text = _text_from_merged_lines(
                    merged_lines,
                    column_count_hint=column_count_hint,
                    page_width=page_width,
                    page_height=page_height,
                )
                if not text:
                    return None, reason, "empty_ocr_text", timings
                return text, reason, None, timings
            if region_failure or not retry_whole_page:
                return None, reason, region_failure or "empty_ocr_text", timings
        text, ocr_error_reason, extract_timings = _extract_ocr_text_from_page(
            page,
            engine=engine,
            table_bboxes=table_bboxes,
            resolution=self._ocr_render_resolution,
            confidence_threshold=self._ocr_confidence_threshold,
            column_count_hint=column_count_hint,
            merge_line_gap_ratio=self._ocr_merge_line_gap_ratio,
            **({"rendered": displaced[0]} if displaced is not None else
               {"check_line_gaps": True} if reason == "cid_dense" else {}),
        )
        # Retain work already spent on empty regions before the full-page retry.
        timings.render_elapsed_s += extract_timings.render_elapsed_s
        timings.input_prepare_elapsed_s += getattr(extract_timings, "input_prepare_elapsed_s", 0.0)
        timings.engine_exec_elapsed_s += getattr(extract_timings, "engine_exec_elapsed_s", 0.0)
        timings.call_elapsed_s += extract_timings.call_elapsed_s
        timings.provider_elapsed_s += extract_timings.provider_elapsed_s
        timings.provider_det_elapsed_s += getattr(extract_timings, "provider_det_elapsed_s", 0.0)
        timings.provider_cls_elapsed_s += getattr(extract_timings, "provider_cls_elapsed_s", 0.0)
        timings.provider_rec_elapsed_s += getattr(extract_timings, "provider_rec_elapsed_s", 0.0)
        timings.provider_crop_count += int(getattr(extract_timings, "provider_crop_count", 0) or 0)
        timings.provider_cls_rotate_positive_count += int(
            getattr(extract_timings, "provider_cls_rotate_positive_count", 0) or 0
        )
        timings.provider_cls_rotate_high_count += int(
            getattr(extract_timings, "provider_cls_rotate_high_count", 0) or 0
        )
        timings.postprocess_elapsed_s += extract_timings.postprocess_elapsed_s
        timings.ocr_lines = [
            dict(line)
            for line in getattr(extract_timings, "ocr_lines", ()) or ()
            if isinstance(line, Mapping)
        ]
        timings.total_elapsed_s = round(time.monotonic() - attempt_started, 6)
        if displaced is not None:
            _, readable, damaged = displaced
            # A page-wide result does not prove every visible line was read.
            # Preserve native evidence and keep unmatched locations reviewable.
            timings.verified_native_lines = readable
            for box in damaged:
                if not any(_ocr_center_in_box(row["bbox"], box) for row in timings.ocr_lines):
                    timings.ocr_region_failures.append({"bbox": list(box), "reason": "unrecovered_text"})
            if text and readable:
                timings.ocr_lines = _merge_native_and_ocr_lines(
                    native_lines=readable, ocr_lines=timings.ocr_lines, replaced=(),
                )
                text = _text_from_merged_lines(
                    timings.ocr_lines, column_count_hint=column_count_hint,
                    page_width=page_width, page_height=page_height,
                )
        if not text:
            return None, reason, ocr_error_reason or "empty_ocr_text", timings
        if displaced is None:
            timings.ocr_region_failures = list(getattr(extract_timings, "ocr_region_failures", ()))
        check_conflicts()
        if displaced is not None and timings.ocr_region_failures:
            timings.ocr_region_evidence, recovered = review_displaced_regions(
                page, displaced[0], timings.ocr_region_failures, timings.ocr_lines,
                table_bboxes, getattr(engine, "text_recognizer", None), self._ocr_confidence_threshold,
            )
            if recovered:
                timings.ocr_lines = _merge_native_and_ocr_lines(
                    native_lines=(), ocr_lines=[*timings.ocr_lines, *recovered], replaced=(),
                )
                text = _text_from_merged_lines(
                    timings.ocr_lines, column_count_hint=column_count_hint,
                    page_width=page_width, page_height=page_height,
                )
            timings.total_elapsed_s = round(time.monotonic() - attempt_started, 6)
        if displaced is not None:
            # Inspect the final gaps after region recovery. A whole line may
            # be absent even when every damaged native box has an OCR hit.
            missed = find_missing_lines(
                page, displaced[0], timings.ocr_lines,
                getattr(engine, "text_recognizer", None), self._ocr_confidence_threshold,
                table_bboxes=table_bboxes,
            )
            timings.ocr_region_failures.extend(missed)
            timings.total_elapsed_s = round(time.monotonic() - attempt_started, 6)
        return text, reason, None, timings

    def parse(self, request: ParseRequest) -> Sequence[Block]:
        cached_blocks = self._get_cached_blocks(request)
        if cached_blocks is not None:
            return self._annotate_parse_cache_state(
                self._rebind_cached_blocks(cached_blocks, request),
                hit=True,
            )

        cache_key = self._parse_cache_key(request)
        if cache_key is None:
            result = self._parse_uncached(request)
            if _resolve_request_parse_cache(request) is False:
                return self._annotate_parse_cache_state(result, hit=False, enabled=False)
            return result
        flight, is_owner = self._acquire_parse_flight(cache_key)
        if not is_owner:
            return self._annotate_parse_cache_state(
                self._rebind_cached_blocks(flight.result(), request),
                hit=True,
            )
        try:
            # Another owner may have completed between the initial cache
            # lookup and flight acquisition. Recheck before heavy work.
            cached_blocks = self._get_cached_blocks(request)
            if cached_blocks is not None:
                self._finish_parse_flight(cache_key, flight, result=cached_blocks)
                return self._annotate_parse_cache_state(
                    self._rebind_cached_blocks(cached_blocks, request),
                    hit=True,
                )
            result = tuple(self._parse_uncached(request))
        except BaseException as exc:
            self._finish_parse_flight(cache_key, flight, error=exc)
            raise
        self._finish_parse_flight(cache_key, flight, result=result)
        return self._annotate_parse_cache_state(result, hit=False)

    def _refiner_for_request(self) -> Any:
        """Per-parse refiner state, or the refiner itself for older injectors.

        A refiner that implements ``begin_request()`` (the built-in LLM refiner)
        gets fresh state. A host-injected object without it is used as-is, so the
        injection contract for custom refiners does not change.
        """

        if self._boundary_refiner is None:
            return None
        begin = getattr(self._boundary_refiner, "begin_request", None)
        if callable(begin):
            return begin()
        return self._boundary_refiner

    def _page_paragraphs(self, text: str, *, boundary_refiner: Any) -> list[str]:
        paragraphs = _split_pdf_page_text(text)
        if self._split_structural_enabled:
            paragraphs = _split_structural_items(paragraphs, min_lines_trigger=self._structural_min_lines)
        if self._split_inline_structural_enabled:
            paragraphs = _split_inline_structural_items(
                paragraphs, min_length_trigger=self._inline_structural_min_length
            )
        if self._split_toc_enabled:
            paragraphs = _split_toc_entries(paragraphs, min_entries_trigger=self._toc_min_entries)
        if self._merge_figure_caption_enabled:
            paragraphs = _merge_figure_caption_paragraphs(paragraphs)
        if self._merge_short_enabled:
            paragraphs = _merge_short_blocks(paragraphs, min_length=self._short_block_min_length)
        if self._merge_table_enabled:
            paragraphs = _merge_table_continuations(paragraphs)
        if self._merge_highlights_enabled:
            paragraphs = _merge_highlights_entries(paragraphs)
        if self._semantic_refiner is not None:
            paragraphs = _refine_with_semantic_similarity(
                paragraphs,
                refiner=self._semantic_refiner,
                merge_threshold=self._semantic_merge_threshold,
                split_threshold=self._semantic_split_threshold,
            )
        if boundary_refiner is not None:
            paragraphs = _refine_low_confidence_paragraphs(
                paragraphs,
                refiner=boundary_refiner,
                min_length=self._llm_min_length,
                min_markers=self._llm_min_markers,
            )
        return paragraphs

    def _parse_uncached(self, request: ParseRequest) -> Sequence[Block]:
        PdfReader = _load_pdf_reader()
        request_enable_ocr = _resolve_request_enable_ocr(request)
        request_dual_channel = _resolve_request_dual_channel(request)
        request_layout_reading_order = _resolve_request_layout_reading_order(request)
        request_ocr_cache = _resolve_request_ocr_cache(request)
        effective_ocr_cache = (
            self._disabled_ocr_cache
            if request_ocr_cache is False
            else get_default_cache()
            if request_ocr_cache is True
            else self._ocr_cache
        )
        effective_ocr_cache_fast_path = bool(
            self._adaptive_ocr_cache_fast_path and effective_ocr_cache.enabled
        )
        fast_text_profile = _uses_pdf_fast_text_profile(request)
        effective_ocr_bad_pages_enabled = (
            self._ocr_bad_pages_enabled
            if request_enable_ocr is None
            else request_enable_ocr
        )
        if fast_text_profile and request_enable_ocr is None:
            effective_ocr_bad_pages_enabled = False
        # Resolve the effective OCR strategy label for observability.
        # "force"  – caller explicitly requested full-document OCR.
        # "auto"   – bad-page detector is active (either from config or caller).
        # "off"    – OCR is disabled.
        if request_enable_ocr is True:
            ocr_strategy = "force"
        elif effective_ocr_bad_pages_enabled:
            ocr_strategy = "auto"
        else:
            ocr_strategy = "off"
        effective_layout_reading_order_enabled = (
            self._layout_reading_order_enabled
            if request_layout_reading_order is None
            else request_layout_reading_order
        )
        if fast_text_profile and request_layout_reading_order is None:
            effective_layout_reading_order_enabled = False
        base_dual_channel_enabled = (
            self._dual_channel_enabled
            if request_dual_channel is None
            else request_dual_channel
        )
        if fast_text_profile and request_dual_channel is None:
            base_dual_channel_enabled = False
        effective_dual_channel_enabled = (
            base_dual_channel_enabled
            or effective_ocr_bad_pages_enabled
            or effective_layout_reading_order_enabled
        )

        # Per-request refiner state: the refiner instance is shared across
        # concurrent parses (one instance is injected in bootstrap), so counters
        # and cache must not live on it.  ``begin_request()`` also replaces the
        # old ``reset()`` call, which cleared another document's budget.
        boundary_refiner = self._refiner_for_request()

        reader = PdfReader(request.file_path)
        page_texts = [page.extract_text() or "" for page in reader.pages]
        layout_pages: list[_PageLayout] = []
        layout_strategy = "full"
        layout_candidate_page_count: int | None = None
        adaptive_layout_page_numbers: set[int] | None = None
        adaptive_table_page_numbers: set[int] | None = None
        adaptive_figure_page_numbers: set[int] | None = None
        adaptive_word_page_numbers: set[int] | None = None
        adaptive_profile = str(request.options.get("profile") or "").strip().lower()
        adaptive_allowed = (
            self._adaptive_dual_channel_enabled
            and effective_dual_channel_enabled
            and request_dual_channel is not True
            and request_layout_reading_order is not True
            and request_enable_ocr is not True
            and not fast_text_profile
            and adaptive_profile
            not in {"table-heavy", "scan-pdf", "large-pdf-ledger"}
        )
        if adaptive_allowed:
            adaptive_layout_work = _select_pdf_layout_work(
                page_texts,
                reader.pages,
                min_cid_tokens=self._ocr_bad_page_min_cid_tokens,
                min_cid_char_ratio=self._ocr_bad_page_min_cid_char_ratio,
                max_page_ratio=self._adaptive_dual_channel_max_page_ratio,
                min_pages=self._adaptive_dual_channel_min_pages,
            )
            if adaptive_layout_work is None:
                layout_strategy = "full-fallback"
            else:
                (
                    adaptive_layout_page_numbers,
                    adaptive_table_page_numbers,
                    adaptive_figure_page_numbers,
                ) = adaptive_layout_work
                adaptive_word_page_numbers = set(adaptive_layout_page_numbers)
                adaptive_word_page_numbers.difference_update(
                    set(adaptive_table_page_numbers)
                    - set(adaptive_figure_page_numbers)
                )
            if adaptive_layout_work is not None and not adaptive_layout_page_numbers:
                # No page has layout/OCR evidence.  pypdf already supplied
                # the native text, so avoid opening pdfplumber altogether.
                effective_dual_channel_enabled = False
                layout_strategy = "adaptive-native-text"
                layout_candidate_page_count = 0
            elif adaptive_layout_work is not None:
                layout_strategy = "adaptive-selective"
                layout_candidate_page_count = len(adaptive_layout_page_numbers)
        if effective_dual_channel_enabled:
            ocr_page_text_fn = (
                partial(
                    self._maybe_recover_page_with_ocr,
                    force_full_page=request_enable_ocr is True,
                )
                if effective_ocr_bad_pages_enabled
                else None
            )
            layout_pages = _extract_pdfplumber_layout(
                request.file_path,
                min_rows=self._dual_table_min_rows,
                min_cols=self._dual_table_min_cols,
                layout_reading_order_enabled=effective_layout_reading_order_enabled,
                ocr_page_text_fn=ocr_page_text_fn,
                review_body_fn=self._review_ocr_body if request_enable_ocr is not True else None,
                preserve_native_fn=(
                    self._preserve_native_script
                    if request_enable_ocr is not True and not self._ocr_image_regions_enabled else None
                ),
                ocr_table_fn=(
                    self._recover_pdf_table_cells
                    if effective_ocr_bad_pages_enabled and self._ocr_provider_settings.enabled
                    and self._ocr_provider_settings.provider.lower() in {
                        "rapidocr", "rapidocr-onnxruntime", "rapidocr_onnxruntime",
                    } else None
                ),
                ocr_cache=effective_ocr_cache,
                ocr_cache_fast_path=effective_ocr_cache_fast_path,
                ocr_cache_identity=_pdf_ocr_cache_identity(
                    self._ocr_provider_settings,
                    render_resolution=self._ocr_render_resolution,
                    confidence_threshold=self._ocr_confidence_threshold,
                    merge_line_gap_ratio=self._ocr_merge_line_gap_ratio,
                    min_cid_tokens=self._ocr_bad_page_min_cid_tokens,
                    min_cid_char_ratio=self._ocr_bad_page_min_cid_char_ratio,
                ),
                page_numbers=adaptive_layout_page_numbers,
                table_page_numbers=adaptive_table_page_numbers,
                figure_page_numbers=adaptive_figure_page_numbers,
                word_page_numbers=adaptive_word_page_numbers,
            )
            # Replace per-page text with the table-stripped pdfplumber text so
            # the existing splitters do not see table contents twice.
            for index, layout in enumerate(layout_pages):
                if index < len(page_texts) and layout.text_without_tables is not None:
                    if (
                        layout.ocr_acceptance_reason == "regions_enhanced"
                        and layout.ocr_lines
                    ):
                        protected_bboxes = tuple(
                            table.bbox
                            for table in layout.tables
                            if getattr(table, "bbox", None) is not None
                        )
                        filtered_lines = _strip_pdf_page_furniture_lines(
                            layout.ocr_lines,
                            page_width=layout.width,
                            page_height=layout.height,
                            protected_bboxes=protected_bboxes,
                        )
                        if filtered_lines != layout.ocr_lines:
                            layout.ocr_lines = filtered_lines
                            layout.text_without_tables = _text_from_merged_lines(
                                filtered_lines,
                                column_count_hint=layout.column_count_hint,
                                page_width=layout.width,
                                page_height=layout.height,
                            )
                            layout.final_text_token_count = _estimate_token_count(
                                layout.text_without_tables
                            )
                    page_texts[index] = layout.text_without_tables
        if self._strip_hf_enabled:
            cleaned_page_texts = _strip_repeated_headers_footers(
                page_texts,
                threshold=self._hf_threshold,
                head_n=self._hf_head_n,
                tail_n=self._hf_tail_n,
                min_line_len=self._hf_min_line_len,
            )
            stripped_page_numbers: set[int] = set()
            for index, (original, cleaned) in enumerate(zip(page_texts, cleaned_page_texts), start=1):
                if original.strip() and original.strip() != cleaned.strip():
                    stripped_page_numbers.add(index)
        else:
            cleaned_page_texts = list(page_texts)
            stripped_page_numbers = set()

        blocks: list[Block] = [
            Block(
                block_id=f"{request.doc_id}-title",
                doc_id=request.doc_id,
                type=BlockType.TITLE,
                content=source_title(request),
                metadata=_provider_metadata({
                    "page": 1,
                    "page_type": "body",
                    "semantic_role": SemanticRole.TITLE.value,
                    "ocr_strategy": ocr_strategy,
                    "pdf_layout_strategy": layout_strategy,
                }, parser_name=self.name),
            )
        ]
        if layout_candidate_page_count is not None:
            blocks[0].metadata["pdf_layout_candidate_page_count"] = layout_candidate_page_count
            blocks[0].metadata["pdf_layout_total_page_count"] = len(page_texts)
            if adaptive_word_page_numbers is not None:
                blocks[0].metadata["pdf_layout_word_page_count"] = len(
                    adaptive_word_page_numbers
                )
        if fast_text_profile:
            blocks[0].metadata["profile_fast_text_path"] = True
        position = 1
        for page_number, page_text in enumerate(cleaned_page_texts, start=1):
            page_layout = (
                layout_pages[page_number - 1]
                if effective_dual_channel_enabled and page_number - 1 < len(layout_pages)
                else None
            )
            figure_breaks = (
                {
                    index: page_layout.figure_text_breaks[figure.bbox]
                    for index, figure in enumerate(page_layout.figure_regions)
                    if figure.bbox in page_layout.figure_text_breaks
                }
                if page_layout is not None and page_text == page_layout.text_without_tables
                and getattr(page_layout, "figure_text_breaks", None)
                else {}
            )
            table_breaks = getattr(page_layout, "table_breaks", ())
            if table_breaks and (page_text != page_layout.text_without_tables
                                 or len(table_breaks) != len(page_layout.tables)):
                table_breaks = ()
            figure_anchors: dict[int, int] = {}
            table_anchors = ()
            scan_table = next(
                (table for table in getattr(page_layout, "tables", ())
                 if getattr(table, "scan_grid", False)), None
            )
            if scan_table:
                # Keep the OCR above and below the table separate, including short labels.
                paragraphs = [line.strip() for line in page_text.splitlines() if line.strip()]
            elif figure_breaks or table_breaks:
                # A native table or figure separates two regions even if their
                # remaining text would otherwise merge into one paragraph.
                paragraphs: list[str] = []
                anchors_by_break: dict[int, int] = {}
                source_lines = page_text.split("\n")
                first_line = 0
                for next_line in sorted(set(figure_breaks.values()) | set(table_breaks) | {len(source_lines)}):
                    paragraphs.extend(self._page_paragraphs(
                        "\n".join(source_lines[first_line:next_line]),
                        boundary_refiner=boundary_refiner,
                    ))
                    anchors_by_break[next_line] = len(paragraphs)
                    first_line = next_line
                table_anchors = tuple(anchors_by_break[i] for i in table_breaks)
                figure_anchors = {
                    index: anchors_by_break[break_at] for index, break_at in figure_breaks.items()
                }
            else:
                paragraphs = self._page_paragraphs(page_text, boundary_refiner=boundary_refiner)
            located_lines = _ocr_lines_by_paragraph(
                paragraphs, getattr(page_layout, "ocr_lines", ()) or ()
            )
            if page_layout is not None:
                _retain_unassigned_reviews(page_layout, located_lines)
            is_highlights_page = _is_highlights_page(paragraphs)
            paragraph_headings = [
                _infer_pdf_structural_heading(paragraph)
                for paragraph in paragraphs
            ]
            paragraph_roles = [
                heading.semantic_role
                if heading is not None
                else _infer_semantic_role(paragraph, is_highlights_page=is_highlights_page)
                for paragraph, heading in zip(paragraphs, paragraph_headings, strict=False)
            ]
            page_type = _infer_page_type(
                page_number=page_number,
                roles=paragraph_roles,
                full_text="\n\n".join(paragraphs),
                has_title=(page_number == 1),
            )
            if page_type == "toc":
                paragraph_roles = [
                    SemanticRole.TOC_ENTRY.value if heading is not None else role
                    for role, heading in zip(paragraph_roles, paragraph_headings, strict=False)
                ]
            sequence = _build_page_content_sequence(
                paragraphs,
                page_layout=page_layout,
                figure_anchors=figure_anchors,
                table_anchors=table_anchors,
            )
            if scan_table:
                # The native proportional anchor does not account for a scan grid
                # occupying most of the page. Use the actual before/after boxes.
                sequence.remove(("table", 0))
                anchor = next((i for i, (kind, j) in enumerate(sequence)
                               if kind == "paragraph" and located_lines[j]
                               and located_lines[j][0]["bbox"][1] >= scan_table.bbox[3]),
                              len(sequence))
                sequence.insert(anchor, ("table", 0))
            if not sequence:
                # Keep an explicit, non-indexable page artifact for every
                # page that has no usable text.  OCR failures use a dedicated
                # reason; genuinely blank/vector-only pages use
                # ``page_without_extractable_content``.  Previously both
                # paths could silently drop the page and raise a document-
                # level ``No extractable text`` error, losing page evidence.
                ocr_empty = page_layout is not None and bool(page_layout.ocr_attempt_reason)
                placeholder_metadata = _provider_metadata(
                    {
                        "page": page_number,
                        "page_type": page_type,
                        "position": position,
                        "kind": "ocr_placeholder" if ocr_empty else "empty_page",
                        "semantic_role": SemanticRole.PARSE_ARTIFACT.value,
                        "index_policy": "skip",
                        "quality_flags": ["ocr_empty_text" if ocr_empty else "empty_page"],
                        "missing_reason": "ocr_empty_text" if ocr_empty else "page_without_extractable_content",
                    },
                    parser_name=self.name,
                )
                if ocr_empty:
                    placeholder_metadata.update(
                        {
                            "ocr_attempted": True,
                            "ocr_attempt_reason": page_layout.ocr_attempt_reason,
                            "ocr_error_reason": page_layout.ocr_error_reason or "empty_ocr_text",
                        }
                    )
                if page_layout is not None:
                    _attach_page_layout_metadata(placeholder_metadata, page_layout)
                blocks.append(
                    Block(
                        block_id=f"{request.doc_id}-ocr-{position}" if ocr_empty else f"{request.doc_id}-empty-{position}",
                        doc_id=request.doc_id,
                        type=BlockType.PARAGRAPH,
                        content="",
                        metadata=placeholder_metadata,
                    )
                )
                position += 1
                continue
            for kind, item_index in sequence:
                if kind == "table":
                    if page_layout is None:
                        continue
                    table = page_layout.tables[item_index]
                    blocks.append(
                        Block(
                            block_id=f"{request.doc_id}-t-{position}",
                            doc_id=request.doc_id,
                            type=BlockType.TABLE,
                            content=table.render_text(),
                            metadata=_provider_metadata({
                                "page": page_number,
                                "page_type": page_type,
                                "position": position,
                                "kind": "table",
                                "semantic_role": SemanticRole.TABLE.value,
                                "rows": table.row_count,
                                "cols": table.col_count,
                                "bbox": table.bbox,
                                "cells": table.cells,
                                "table_index": item_index + 1,
                            }, parser_name=self.name),
                        )
                    )
                    _attach_page_layout_metadata(blocks[-1].metadata, page_layout)
                    if getattr(table, "ocr_lines", None):
                        blocks[-1].metadata.update(
                            source_kind="pdf_ocr_fallback" if table.scan_grid else "pdf_native_table",
                            lines=table.ocr_lines, ocr_attempted=True, ocr_fallback_used=True,
                        )
                    if getattr(table, "native_notes", None):
                        blocks[-1].metadata["native_cell_review"] = table.native_notes
                        if any(note["status"] == "needs_review" for note in table.native_notes):
                            blocks[-1].metadata.setdefault("quality_flags", []).append("native_cell_ambiguous")
                    if getattr(table, "visual_blanks", None):
                        blocks[-1].metadata["ocr_visual_blanks"] = table.visual_blanks
                    if getattr(table, "unresolved_cells", None):
                        blocks[-1].metadata.update(
                            ocr_attempted=True, ocr_unresolved_cells=table.unresolved_cells,
                        )
                        blocks[-1].metadata.setdefault("quality_flags", []).append("unresolved_table_cells")
                    source_region = _pdf_source_region(
                        kind="pdf_table",
                        page_number=page_number,
                        bbox=table.bbox,
                        page_layout=page_layout,
                    )
                    if source_region is not None:
                        # Lets the reader show the original table image without
                        # re-deriving where the table was.
                        blocks[-1].metadata["source_region"] = source_region
                    position += 1
                    continue
                if kind == "image":
                    if page_layout is None:
                        continue
                    figure = page_layout.figure_regions[item_index]
                    caption_confidence = getattr(figure, "caption_confidence", None)
                    figure_kind = str(getattr(figure, "figure_kind", "") or "").strip()
                    metadata = _provider_metadata({
                        "page": page_number,
                        "page_type": page_type,
                        "position": position,
                        "kind": "image",
                        "semantic_role": SemanticRole.IMAGE.value,
                        "bbox": figure.bbox,
                        "source_kind": figure.source_kind,
                        "figure_index": item_index + 1,
                    }, parser_name=self.name)
                    if isinstance(caption_confidence, (int, float)):
                        metadata["caption_confidence"] = float(caption_confidence)
                    if figure_kind:
                        metadata["figure_kind"] = figure_kind
                    if figure.object_name:
                        metadata["object_name"] = figure.object_name
                    _attach_page_layout_metadata(metadata, page_layout)
                    source_region = _pdf_source_region(
                        kind="pdf_figure",
                        page_number=page_number,
                        bbox=figure.bbox,
                        page_layout=page_layout,
                    )
                    if source_region is not None:
                        metadata["source_region"] = source_region
                    blocks.append(
                        Block(
                            block_id=f"{request.doc_id}-i-{position}",
                            doc_id=request.doc_id,
                            type=BlockType.IMAGE,
                            content=figure.description,
                            metadata=metadata,
                        )
                    )
                    position += 1
                    continue

                paragraph = paragraphs[item_index]
                semantic_role = paragraph_roles[item_index]
                structural_heading = paragraph_headings[item_index]
                metadata: dict[str, Any] = _provider_metadata({
                    "page": page_number,
                    "page_type": page_type,
                    "position": position,
                    "page_position": item_index + 1,
                    "semantic_role": semantic_role,
                }, parser_name=self.name)
                if structural_heading is not None and page_type != "toc":
                    metadata.update(
                        {
                            "is_section_heading": True,
                            "heading_level": structural_heading.heading_level,
                            "section_no": structural_heading.section_no,
                            "normalized_title": structural_heading.normalized_title,
                        }
                    )
                if page_layout is not None:
                    _attach_page_layout_metadata(metadata, page_layout)
                    if (
                        page_layout.ocr_fallback_reason is not None
                        and page_layout.ocr_acceptance_reason != "regions_enhanced"
                    ):
                        metadata["source_kind"] = "pdf_ocr_fallback"
                    ocr_lines = located_lines[item_index]
                    if ocr_lines:
                        metadata["lines"] = ocr_lines
                        line_sources = {
                            str(line.get("source_kind") or "") for line in ocr_lines
                        }
                        if "pdf_ocr_fallback" in line_sources:
                            metadata["source_kind"] = "pdf_ocr_fallback"
                        elif (
                            line_sources == {"pdf_native_text"}
                            and page_layout.ocr_acceptance_reason == "regions_enhanced"
                        ):
                            metadata["source_kind"] = "pdf_native_text"
                        ocr_bbox = _bbox_union_from_line_records(ocr_lines)
                        if ocr_bbox is not None:
                            metadata["bbox"] = ocr_bbox
                        # Text transcribed from a picture is countable on the block
                        # that carries it: a consumer (or a gate) can find the
                        # sentences that came from an image instead of the page's
                        # own text layer without walking every line.
                        picture_lines = [
                            line
                            for line in ocr_lines
                            if str(line.get("source_kind") or "") == "pdf_ocr_image_region"
                        ]
                        if picture_lines:
                            metadata["ocr_image_region_lines"] = len(picture_lines)
                            metadata["source_kind"] = "pdf_ocr_image_region"
                if fast_text_profile:
                    metadata["profile_fast_text_path"] = True
                if page_number in stripped_page_numbers:
                    metadata["header_footer_stripped"] = True
                blocks.append(
                    Block(
                        block_id=f"{request.doc_id}-p-{position}",
                        doc_id=request.doc_id,
                        type=BlockType.PARAGRAPH,
                        content=paragraph,
                        metadata=metadata,
                    )
                )
                position += 1
        if self._merge_cross_page_enabled:
            blocks = _merge_cross_page_paragraph_blocks(blocks)
        _link_table_continuations(blocks, doc_id=request.doc_id)
        if len(blocks) == 1:
            raise RuntimeError("No extractable text found in PDF")
        header_enabled = request.options.get("header_evidence", self._header_evidence) is True
        page_enabled = request.options.get("page_evidence", self._page_evidence) is True
        if header_enabled or page_enabled:
            # Store once on the document title, outside paragraph reading order.
            # Use the local provider only. A header retry must not send a page
            # to a remote service or bypass the request's OCR opt-out.
            engine = None
            if effective_ocr_bad_pages_enabled and self._ocr_provider_settings.provider.lower() in {
                "rapidocr", "rapidocr-onnxruntime", "rapidocr_onnxruntime",
            }:
                engine, _, _ = self._ensure_pdf_ocr_engine()
            if header_enabled:
                blocks[0].metadata["header_evidence"] = _pdf_header_evidence(
                    request.file_path, engine=engine, threshold=self._ocr_confidence_threshold,
                    ocr_requested=effective_ocr_bad_pages_enabled,
                )
            if page_enabled:
                blocks[0].metadata["page_evidence"] = extract_pdf_pages(
                    request.file_path, ocr_requested=effective_ocr_bad_pages_enabled,
                    recognize=partial(_page_ocr, engine, self._ocr_confidence_threshold)
                    if engine is not None else None,
                )
        result = tuple(blocks)
        self._store_cached_blocks(request, result)
        return result


def _page_ocr(engine, threshold, image, width, height):
    if isinstance(engine, RapidOcrEngineAdapter):
        detected, _ = engine(image, full_pdf_page=True)
    else:
        detected, _ = engine(image)
    lines = _collect_ocr_lines(detected, confidence_threshold=threshold,
                               column_count_hint=1, page_width=image.shape[1])
    records = _ocr_line_records(
        [lines], rendered_width=image.shape[1], rendered_height=image.shape[0],
        page_width=width, page_height=height,
    )
    return [{"text": row["text"], "bbox": list(row["bbox"]), "confidence": row["confidence"]}
            for row in records]


def _pdf_header_evidence(file_path, *, engine, threshold, ocr_requested):
    """Keep first-page words and unmerged local OCR boxes in displayed PDF points."""
    header = {"page": 1, "coordinate_system": "display_pt_top_left", "channels": []}
    try:
        import pdfplumber

        with pdfplumber.open(file_path, pages=[1]) as document:
            page = document.pages[0]
            width, height = float(page.width), float(page.height)
            left, top = page.bbox[:2]
            # pdfplumber renders the full page before clipping. Bound both
            # dimensions and the initial raster size for unusual page formats.
            if min(width, height) <= 0 or max(width, height) > 2400 or width * height > 2_000_000:
                return {**header, "error": "unsupported_page_size"}
            header.update(width=width, height=height, rotation=int(page.rotation or 0))
            crop = page.crop((left, top, left + width, top + height * 0.4))
            words = [
                {"text": word["text"], "confidence": None,
                 "bbox": [round(word["x0"] - left, 3), round(word["top"] - top, 3),
                          round(word["x1"] - left, 3), round(word["bottom"] - top, 3)]}
                for word in crop.extract_words()
            ]
            if words:
                header["channels"].append({"name": "native", "tokens": words})
            if not ocr_requested:
                return header
            if engine is None:
                return {**header, "error": "local_ocr_unavailable"}
            import numpy as np

            # Image-only forms have no native observation to corroborate
            # short tokens. Supply a third scale without lowering confidence.
            for dpi in ((144, 216) if words else (144, 180, 216)):
                image = crop.to_image(resolution=dpi, antialias=True).original
                detected, _ = engine(np.asarray(image))
                lines = _collect_ocr_lines(detected, confidence_threshold=threshold,
                                           column_count_hint=1, page_width=image.width)
                records = _ocr_line_records(
                    [lines], rendered_width=image.width, rendered_height=image.height,
                    page_width=width, page_height=height, source_height=crop.height,
                )
                header["channels"].append({
                    "name": f"ocr_{dpi}",
                    "tokens": [{"text": row["text"], "bbox": list(row["bbox"]),
                                "confidence": row["confidence"]} for row in records],
                })
    except Exception as exc:
        # Optional evidence must not destroy an otherwise readable document.
        return {**header, "error": _classify_ocr_error(exc)}
    return header


def _table_row_labels(cells: Sequence[Sequence[str]], *, header_rows: int = 1) -> tuple[str, ...]:
    """The first column of a table, without its header rows."""

    if header_rows <= 0:
        return tuple(_normalize_inline_whitespace(row[0]) for row in cells if row)
    return tuple(
        _normalize_inline_whitespace(row[0]) for row in list(cells)[header_rows:] if row
    )


def _table_header_signature(cells: Sequence[Sequence[str]]) -> tuple[str, ...]:
    if not cells:
        return ()
    return tuple(_normalize_inline_whitespace(cell) for cell in cells[0])


#: How many pages apart two tables may be and still be one table continued.  Two
#: pages covers the usual catalogue layout, where a figure page sits between the
#: pages of a wide parts table.
_TABLE_CONTINUATION_MAX_PAGE_GAP = 2


def _table_continuation_kind(
    previous: Sequence[Sequence[str]], current: Sequence[Sequence[str]]
) -> str:
    """How the table on the next page continues the one before it.

    A catalogue table is often wider than the page: the same rows come back with
    another block of columns, so the row labels repeat and the header row changes
    (``column_continuation``).  A table longer than the page instead repeats its
    header and brings new rows (``row_continuation``).  Telling them apart is what
    lets a consumer know whether a repeated label is the same item or a new one.
    """

    if not previous or not current:
        return ""
    previous_labels = _table_row_labels(previous)
    current_labels = _table_row_labels(current)
    if (
        len(previous_labels) >= 2
        and previous_labels == current_labels
        and len(previous) == len(current)
        and _table_header_signature(previous) != _table_header_signature(current)
    ):
        return "column_continuation"
    previous_header = _table_header_signature(previous)
    if (
        len(previous_header) >= 2
        and any(previous_header)
        and previous_header == _table_header_signature(current)
        and previous_labels != current_labels
    ):
        return "row_continuation"
    return ""


def _link_table_continuations(blocks: Sequence[Block], *, doc_id: str) -> None:
    """Record that a table continues on the following page.

    The physical tables stay as they are -- the reader still shows one grid per
    page -- but each one now says which group it belongs to, which table it
    continues, and how (columns or rows).  Without this a consumer sees unrelated
    tables that repeat the same row labels, and cannot tell a continued table from
    a new one.
    """

    last_table_by_page: dict[int, Block] = {}
    group_members: dict[str, list[Block]] = {}
    group_start_page: dict[str, int] = {}
    previous: Block | None = None
    for block in blocks:
        if block.type != BlockType.TABLE:
            continue
        metadata = block.metadata if isinstance(block.metadata, dict) else {}
        try:
            page_number = int(metadata.get("page") or 0)
        except (TypeError, ValueError):
            page_number = 0
        cells = metadata.get("cells")
        rows = cells if isinstance(cells, list) else []
        if previous is not None and page_number > 0:
            previous_metadata = previous.metadata if isinstance(previous.metadata, dict) else {}
            previous_page = int(previous_metadata.get("page") or 0)
            gap = page_number - previous_page
            if 0 < gap <= _TABLE_CONTINUATION_MAX_PAGE_GAP:
                kind = _table_continuation_kind(previous_metadata.get("cells") or [], rows)
                # A repeated header is only meaningful on the immediately following
                # page; matching row labels are strong enough to bridge one figure
                # page, which is how catalogue tables usually continue.
                if kind and (gap == 1 or kind == "column_continuation"):
                    group_id = str(
                        previous_metadata.get("continuation_group_id")
                        or f"{doc_id}:tblgrp:p{previous_page}"
                    )
                    group_start_page.setdefault(group_id, previous_page)
                    for target in (previous_metadata, metadata):
                        target["continuation_group_id"] = group_id
                        target["table_group_id"] = group_id
                        target["continuation_kind"] = kind
                    metadata["is_continuation"] = True
                    metadata["continues_from"] = previous.block_id
                    previous_metadata["continues_to"] = block.block_id
                    members = group_members.setdefault(group_id, [previous])
                    if block not in members:
                        members.append(block)
        if page_number > 0:
            last_table_by_page[page_number] = block
            previous = block
    # The whole group carries the span it covers, not just the pair that last met.
    for group_id, members in group_members.items():
        pages = [
            int(member.metadata.get("page") or 0)
            for member in members
            if isinstance(member.metadata, dict)
        ]
        span = [group_start_page.get(group_id, min(pages)), max(pages)]
        for member in members:
            if isinstance(member.metadata, dict):
                member.metadata["page_span"] = list(span)


def _split_pdf_page_text(text: str) -> list[str]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    paragraphs: list[str] = []
    current_lines: list[str] = []
    for raw_line in normalized.split("\n"):
        if not raw_line.strip():
            if current_lines:
                paragraphs.append("\n".join(current_lines))
                current_lines = []
            continue
        current_lines.append(raw_line)
    if current_lines:
        paragraphs.append("\n".join(current_lines))
    return paragraphs


_PDF_CROSS_PAGE_TERMINAL_PATTERN = re.compile(r"[。！？.!?][\"'”’）)\]\s]*$")
_PDF_CROSS_PAGE_CONTINUATION_REJECT_PATTERN = re.compile(
    r"^\s*(?:"
    r"第\s*[\d一二三四五六七八九十百千]+\s*[章节条款]|"
    r"\d+(?:\.\d+)*[.)、]?\s+\S|"
    r"[A-Z]\.\s+\S|"
    r"\([0-9A-Za-z]\)\s+\S|"
    r"[•·\-–—]\s+\S|"
    r"NOTE[:：]|WARNING[:：]|CAUTION[:：]"
    r")",
    re.IGNORECASE,
)


def _merge_cross_page_paragraph_blocks(blocks: Sequence[Block]) -> list[Block]:
    """Merge obvious paragraph continuations split only by a PDF page break."""

    if len(blocks) <= 2:
        return list(blocks)

    merged: list[Block] = []
    for block in blocks:
        if merged and _should_merge_cross_page_blocks(merged[-1], block):
            previous = merged[-1]
            current_page = _block_page(block)
            metadata = dict(previous.metadata)
            metadata["page_end"] = current_page
            # Preserve the complete physical page span when a paragraph is
            # merged across a page boundary.  Downstream IR/coverage views
            # use this span to keep every source page auditable even though
            # the semantic unit is represented as one paragraph block.
            previous_start_page = _block_page(previous) or current_page
            metadata["page_span"] = [previous_start_page, current_page]
            metadata["cross_page_continuation"] = True
            # A box on the first page cannot describe a multi-page paragraph.
            metadata.pop("bbox", None)
            block_ids = list(metadata.get("merged_block_ids") or [previous.block_id])
            block_ids.append(block.block_id)
            metadata["merged_block_ids"] = block_ids
            previous_lines = [
                dict(line)
                for line in metadata.get("lines", ()) or ()
                if isinstance(line, Mapping)
            ]
            current_lines = [
                dict(line)
                for line in (block.metadata or {}).get("lines", ()) or ()
                if isinstance(line, Mapping)
            ]
            if current_lines:
                metadata["lines"] = previous_lines + current_lines
            # Record offsets into the joined text before discarding page
            # boundaries. A page span alone cannot establish text provenance.
            joined = _join_cross_page_paragraph_text(previous.content, block.content)
            right_start = len(joined) - len(block.content.lstrip())
            left_end = min(right_start, len(previous.content.rstrip()))
            segments = list(metadata.get("page_segments") or [
                {"page": previous_start_page, "start": 0, "end": len(previous.content)}
            ])
            segments[-1] = {**segments[-1], "end": left_end}
            segments.append({"page": current_page, "start": right_start, "end": len(joined)})
            metadata["page_segments"] = segments
            merged[-1] = Block(
                block_id=previous.block_id,
                doc_id=previous.doc_id,
                type=previous.type,
                content=joined,
                metadata=metadata,
            )
            continue
        merged.append(block)
    return merged


def _should_merge_cross_page_blocks(previous: Block, current: Block) -> bool:
    if previous.type != BlockType.PARAGRAPH or current.type != BlockType.PARAGRAPH:
        return False
    if previous.doc_id != current.doc_id:
        return False
    if (current.metadata.get("ocr_region_failures") or current.metadata.get("ocr_error_reason")
            or current.metadata.get("ocr_region_evidence")
            or current.metadata.get("unassigned_ocr_reviews")):
        # Keep page-specific OCR diagnostics on the page that raised them.
        return False
    previous_page = _block_page(previous)
    current_page = _block_page(current)
    if previous_page is None or current_page is None:
        return False
    previous_end_page = _block_page_end(previous) or previous_page
    if current_page != previous_end_page + 1:
        return False
    if not _is_body_paragraph_block(previous) or not _is_body_paragraph_block(current):
        return False

    left = previous.content.strip()
    right = current.content.strip()
    if len(left) < 12 or len(right) < 2:
        return False
    if _PDF_CROSS_PAGE_TERMINAL_PATTERN.search(left):
        return False
    if _PDF_CROSS_PAGE_CONTINUATION_REJECT_PATTERN.match(right):
        return False
    if _looks_like_pdf_heading(right):
        return False
    if _starts_with_sentence_continuation(right):
        return True
    if left[-1:] in {",", "，", "、", ";", "；", ":", "：", "-", "‑", "–", "—", "/"}:
        return True
    return _is_cjk(left[-1:]) and _is_cjk(right[:1])


def _is_body_paragraph_block(block: Block) -> bool:
    role = str(block.metadata.get("semantic_role") or SemanticRole.PARAGRAPH.value)
    if role != SemanticRole.PARAGRAPH.value:
        return False
    page_type = str(block.metadata.get("page_type") or "body")
    return page_type not in {"toc", "front_matter", "signature"}


def _block_page(block: Block) -> int | None:
    try:
        return int(block.metadata.get("page"))
    except (TypeError, ValueError):
        return None


def _block_page_end(block: Block) -> int | None:
    try:
        return int(block.metadata.get("page_end"))
    except (TypeError, ValueError):
        return None


def _join_cross_page_paragraph_text(left: str, right: str) -> str:
    left = left.rstrip()
    right = right.lstrip()
    if not left:
        return right
    if not right:
        return left
    if left.endswith(("-", "‑")):
        return left[:-1] + right
    separator = " " if _needs_boundary_space(left[-1], right[0]) else ""
    return f"{left}{separator}{right}"


def _needs_boundary_space(left_char: str, right_char: str) -> bool:
    if not left_char or not right_char:
        return False
    if right_char in "，,。.!?！？；;：:、)]}）】":
        return False
    if left_char in "([（【":
        return False
    if _is_cjk(left_char) or _is_cjk(right_char):
        return False
    return left_char.isalnum() and right_char.isalnum()


def _is_cjk(char: str) -> bool:
    return bool(char) and "\u3400" <= char <= "\u9fff"


def _starts_with_sentence_continuation(text: str) -> bool:
    stripped = text.lstrip()
    if not stripped:
        return False
    first = stripped[0]
    return first.islower() or _is_cjk(first)


def _looks_like_pdf_heading(text: str) -> bool:
    compact = " ".join(text.split())
    if len(compact) > 80:
        return False
    if _DOCX_CHAPTER_HEADING_PATTERN.match(compact):
        return True
    if _DOCX_NUMBERED_HEADING_PATTERN.match(compact):
        return True
    return bool(
        re.match(
            r"^(?:Chapter|Section|Appendix|Annex)\s+[A-Z0-9一二三四五六七八九十]",
            compact,
            re.IGNORECASE,
        )
    )


def _extract_pdf_figure_regions(
    page: Any,
    *,
    page_number: int,
    table_bboxes: Sequence[tuple[float, float, float, float]],
    words: Sequence[Mapping[str, Any]] | None = None,
) -> list[_FigureRegion]:
    page_width = float(page.width or 0.0)
    page_height = float(page.height or 0.0)
    if page_width <= 0.0 or page_height <= 0.0:
        return []

    try:
        raw_images = list(getattr(page, "images", None) or [])
    except Exception:
        return []
    if not raw_images:
        return []

    text_lines = _extract_pdf_text_lines(page, words=words)
    figure_regions: list[_FigureRegion] = []
    for raw_image in raw_images:
        bbox = _extract_pdf_object_bbox(raw_image, page_height=page_height)
        if bbox is None:
            continue
        description = _describe_pdf_figure_region(
            bbox=bbox,
            text_lines=text_lines,
            page_number=page_number,
        )
        if not _is_meaningful_pdf_figure_bbox(
            bbox,
            page_width=page_width,
            page_height=page_height,
            table_bboxes=table_bboxes,
            caption_confidence=description.caption_confidence,
        ):
            continue
        object_name = str(raw_image.get("name") or "").strip() or None
        figure_regions.append(
            _FigureRegion(
                bbox=bbox,
                description=description.text,
                source_kind="pdf-image",
                object_name=object_name,
                caption_confidence=description.caption_confidence,
                figure_kind=description.figure_kind,
            )
        )
    return figure_regions


def _extract_pdf_object_bbox(
    obj: Mapping[str, Any],
    *,
    page_height: float,
) -> tuple[float, float, float, float] | None:
    x0 = _coerce_float(obj.get("x0"))
    x1 = _coerce_float(obj.get("x1"))
    top = _coerce_float(obj.get("top"))
    bottom = _coerce_float(obj.get("bottom"))
    if top is None or bottom is None:
        y0 = _coerce_float(obj.get("y0"))
        y1 = _coerce_float(obj.get("y1"))
        if y0 is None or y1 is None:
            return None
        top = page_height - y1
        bottom = page_height - y0
    if x0 is None or x1 is None:
        return None
    left = min(x0, x1)
    right = max(x0, x1)
    upper = min(top, bottom)
    lower = max(top, bottom)
    if right - left <= 1.0 or lower - upper <= 1.0:
        return None
    return (left, upper, right, lower)


def _coerce_float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not (result == result):
        return None
    return result


def _is_meaningful_pdf_figure_bbox(
    bbox: tuple[float, float, float, float],
    *,
    page_width: float,
    page_height: float,
    table_bboxes: Sequence[tuple[float, float, float, float]],
    caption_confidence: float = 0.0,
) -> bool:
    width = bbox[2] - bbox[0]
    height = bbox[3] - bbox[1]
    if width < 18.0 or height < 18.0:
        return False
    if page_width <= 0.0 or page_height <= 0.0:
        return False
    area_ratio = _bbox_area(bbox) / max(page_width * page_height, 1.0)
    if area_ratio >= 0.8 and caption_confidence < 0.8:
        return False
    if area_ratio < 0.0015 and caption_confidence < 0.8:
        return False
    if _is_pdf_header_footer_noise_bbox(
        bbox,
        page_width=page_width,
        page_height=page_height,
        area_ratio=area_ratio,
        caption_confidence=caption_confidence,
    ):
        return False
    for table_bbox in table_bboxes:
        if _bbox_overlap_ratio(bbox, table_bbox) >= 0.75:
            return False
    return True


def _is_pdf_header_footer_noise_bbox(
    bbox: tuple[float, float, float, float],
    *,
    page_width: float,
    page_height: float,
    area_ratio: float,
    caption_confidence: float,
) -> bool:
    if page_width <= 0.0 or page_height <= 0.0:
        return False
    if caption_confidence >= 0.8:
        return False

    top_edge = bbox[1] <= page_height * 0.12 and bbox[3] <= page_height * 0.22
    bottom_edge = bbox[3] >= page_height * 0.88 and bbox[1] >= page_height * 0.76
    negative_top_margin = bbox[1] < 0.0 and bbox[3] <= page_height * 0.24
    near_horizontal_edge = bbox[0] <= page_width * 0.08 or bbox[2] >= page_width * 0.92

    if negative_top_margin:
        return True
    if area_ratio <= 0.055 and (top_edge or bottom_edge):
        return True
    if area_ratio <= 0.018 and near_horizontal_edge and (bbox[1] <= page_height * 0.2 or bbox[3] >= page_height * 0.8):
        return True
    return False


def _bbox_area(bbox: tuple[float, float, float, float]) -> float:
    return max(0.0, bbox[2] - bbox[0]) * max(0.0, bbox[3] - bbox[1])


def _bbox_intersection_area(
    left: tuple[float, float, float, float],
    right: tuple[float, float, float, float],
) -> float:
    overlap_x0 = max(left[0], right[0])
    overlap_y0 = max(left[1], right[1])
    overlap_x1 = min(left[2], right[2])
    overlap_y1 = min(left[3], right[3])
    if overlap_x1 <= overlap_x0 or overlap_y1 <= overlap_y0:
        return 0.0
    return (overlap_x1 - overlap_x0) * (overlap_y1 - overlap_y0)


def _bbox_overlap_ratio(
    bbox: tuple[float, float, float, float],
    other: tuple[float, float, float, float],
) -> float:
    bbox_area = _bbox_area(bbox)
    if bbox_area <= 0.0:
        return 0.0
    return _bbox_intersection_area(bbox, other) / bbox_area


def _extract_pdf_text_lines(
    page: Any,
    *,
    words: Sequence[Mapping[str, Any]] | None = None,
) -> list[_PdfTextLine]:
    if words is None:
        try:
            words = page.extract_words() or []
        except Exception:
            return []
    if not words:
        return []

    normalized_words: list[tuple[float, float, float, float, str]] = []
    for word in words:
        text = " ".join(str(word.get("text") or "").split())
        if not text:
            continue
        x0 = _coerce_float(word.get("x0"))
        x1 = _coerce_float(word.get("x1"))
        top = _coerce_float(word.get("top"))
        bottom = _coerce_float(word.get("bottom"))
        if x0 is None or x1 is None or top is None or bottom is None:
            continue
        normalized_words.append((min(x0, x1), min(top, bottom), max(x0, x1), max(top, bottom), text))
    if not normalized_words:
        return []

    normalized_words.sort(key=lambda item: (item[1], item[0]))
    lines: list[_PdfTextLine] = []
    current_words: list[tuple[float, float, float, float, str]] = []
    current_top = 0.0
    for word in normalized_words:
        if not current_words:
            current_words = [word]
            current_top = word[1]
            continue
        if abs(word[1] - current_top) <= 3.0:
            current_words.append(word)
            current_top = min(current_top, word[1])
            continue
        lines.append(_build_pdf_text_line(current_words))
        current_words = [word]
        current_top = word[1]
    if current_words:
        lines.append(_build_pdf_text_line(current_words))
    return lines


def _build_pdf_text_line(words: Sequence[tuple[float, float, float, float, str]]) -> _PdfTextLine:
    text = " ".join(word[4] for word in words)
    return _PdfTextLine(
        text=text,
        x0=min(word[0] for word in words),
        top=min(word[1] for word in words),
        x1=max(word[2] for word in words),
        bottom=max(word[3] for word in words),
    )


def _describe_pdf_figure_region(
    *,
    bbox: tuple[float, float, float, float],
    text_lines: Sequence[_PdfTextLine],
    page_number: int,
) -> _FigureDescription:
    nearby_lines: list[tuple[int, float, int]] = []
    center_x = (bbox[0] + bbox[2]) / 2.0
    for index, line in enumerate(text_lines):
        line_text = " ".join(line.text.split())
        if not line_text:
            continue
        overlap_ratio = _horizontal_overlap_ratio(bbox[0], bbox[2], line.x0, line.x1)
        if overlap_ratio < 0.18 and not (line.x0 <= center_x <= line.x1):
            continue
        below_distance = line.top - bbox[3]
        above_distance = bbox[1] - line.bottom
        if -6.0 <= below_distance <= 60.0:
            nearby_lines.append((0, below_distance, index))
        elif 0.0 <= above_distance <= 28.0:
            nearby_lines.append((1, above_distance, index))

    keyword_matches = [
        candidate
        for candidate in nearby_lines
        if _PDF_FIGURE_KEYWORD_PATTERN.search(text_lines[candidate[2]].text)
        or _FIGURE_CAPTION_LABEL_PATTERN.match(text_lines[candidate[2]].text.strip())
    ]
    if not keyword_matches:
        text = f"第 {page_number} 页图示区域"
        return _FigureDescription(text=text, caption_confidence=0.15, figure_kind="generic")

    keyword_matches.sort(key=lambda item: (item[0], item[1], item[2]))
    line_index = keyword_matches[0][2]
    primary = " ".join(text_lines[line_index].text.split())
    if not primary:
        text = f"第 {page_number} 页图示区域"
        return _FigureDescription(text=text, caption_confidence=0.15, figure_kind="generic")

    parts = [primary]
    primary_is_label = bool(_FIGURE_CAPTION_LABEL_PATTERN.match(primary))
    appended_following = False
    if line_index + 1 < len(text_lines):
        following = text_lines[line_index + 1]
        following_text = " ".join(following.text.split())
        if (
            following_text
            and following.top - text_lines[line_index].bottom <= 16.0
            and _horizontal_overlap_ratio(bbox[0], bbox[2], following.x0, following.x1) >= 0.12
            and not _looks_heading_like(following_text)
        ):
            if primary_is_label or len(primary) <= 28:
                parts.append(following_text)
                appended_following = True

    description = " ".join(part for part in parts if part).strip()
    if description:
        description = description[:160]
        return _FigureDescription(
            text=description,
            caption_confidence=_pdf_figure_caption_confidence(
                description,
                primary_is_label=primary_is_label,
                appended_following=appended_following,
            ),
            figure_kind=_infer_pdf_figure_kind(description),
        )
    text = f"第 {page_number} 页图示区域"
    return _FigureDescription(text=text, caption_confidence=0.15, figure_kind="generic")


def _pdf_figure_caption_confidence(
    description: str,
    *,
    primary_is_label: bool,
    appended_following: bool,
) -> float:
    if _is_generic_pdf_figure_description(description):
        return 0.15
    has_keyword = bool(_PDF_FIGURE_KEYWORD_PATTERN.search(description))
    if primary_is_label and appended_following:
        return 0.95
    if primary_is_label or has_keyword:
        return 0.9
    return 0.65


def _infer_pdf_figure_kind(description: str) -> str:
    text = str(description or "")
    if not text or _is_generic_pdf_figure_description(text):
        return "generic"
    if re.search(r"(?:流程图|flow\s*chart|flowchart|workflow)", text, re.IGNORECASE):
        return "flowchart"
    if re.search(r"(?:结构图|组织机构图|组织架构|structure|organization(?:al)?\s+chart)", text, re.IGNORECASE):
        return "structure"
    if re.search(r"(?:示意图|原理图|布置图|diagram|schematic|layout)", text, re.IGNORECASE):
        return "diagram"
    if re.search(r"(?:Chart|Graph|曲线图|柱状图|折线图|图表)", text, re.IGNORECASE):
        return "chart"
    if re.search(r"(?:Photo|Image|Illustration|图片|照片|插图)", text, re.IGNORECASE):
        return "illustration"
    if re.search(r"(?:Fig\.?|Figure|图\s*[A-Za-z0-9一二三四五六七八九十.-]+)", text, re.IGNORECASE):
        return "figure"
    return "figure"


def _horizontal_overlap_ratio(left0: float, left1: float, right0: float, right1: float) -> float:
    overlap = min(left1, right1) - max(left0, right0)
    if overlap <= 0.0:
        return 0.0
    shortest = min(max(left1 - left0, 1.0), max(right1 - right0, 1.0))
    return overlap / shortest


def _filter_repeated_pdf_figure_regions(layouts: Sequence[_PageLayout]) -> None:
    repeated_signatures: dict[tuple[int, int, int, int], int] = {}
    for layout in layouts:
        for figure in layout.figure_regions:
            signature = _pdf_figure_signature(figure.bbox, page_width=layout.width, page_height=layout.height)
            if signature is None:
                continue
            repeated_signatures[signature] = repeated_signatures.get(signature, 0) + 1

    for layout in layouts:
        if not layout.figure_regions:
            continue
        filtered: list[_FigureRegion] = []
        for figure in layout.figure_regions:
            signature = _pdf_figure_signature(figure.bbox, page_width=layout.width, page_height=layout.height)
            repeat_count = repeated_signatures.get(signature, 0) if signature is not None else 0
            if _should_drop_repeated_pdf_figure_region(
                figure,
                repeat_count=repeat_count,
                page_width=layout.width,
                page_height=layout.height,
            ):
                continue
            filtered.append(figure)
        layout.figure_regions = filtered


def _should_drop_repeated_pdf_figure_region(
    figure: _FigureRegion,
    *,
    repeat_count: int,
    page_width: float,
    page_height: float,
) -> bool:
    if repeat_count < 3 or page_width <= 0.0 or page_height <= 0.0:
        return False
    caption_confidence = float(getattr(figure, "caption_confidence", 0.0) or 0.0)
    if caption_confidence >= 0.75:
        return False

    figure_kind = str(getattr(figure, "figure_kind", "") or "").strip().lower()
    if figure_kind and figure_kind not in {"generic", "image", "illustration"}:
        return False

    area_ratio = _bbox_area(figure.bbox) / max(page_width * page_height, 1.0)
    if not _is_generic_pdf_figure_description(figure.description) and area_ratio > 0.012:
        return False
    if _is_margin_figure_region(figure.bbox, page_width=page_width, page_height=page_height):
        return True
    if area_ratio <= 0.012:
        return True
    return repeat_count >= 5 and area_ratio <= 0.03


def _pdf_figure_signature(
    bbox: tuple[float, float, float, float],
    *,
    page_width: float,
    page_height: float,
) -> tuple[int, int, int, int] | None:
    if page_width <= 0.0 or page_height <= 0.0:
        return None
    width = bbox[2] - bbox[0]
    height = bbox[3] - bbox[1]
    return (
        int(round((bbox[0] / page_width) * 100)),
        int(round((bbox[1] / page_height) * 100)),
        int(round((width / page_width) * 100)),
        int(round((height / page_height) * 100)),
    )


def _is_margin_figure_region(
    bbox: tuple[float, float, float, float],
    *,
    page_width: float,
    page_height: float,
) -> bool:
    if page_width <= 0.0 or page_height <= 0.0:
        return False
    area_ratio = _bbox_area(bbox) / max(page_width * page_height, 1.0)
    if area_ratio > 0.03:
        return False
    return bbox[1] <= page_height * 0.18 or bbox[3] >= page_height * 0.82


def _is_generic_pdf_figure_description(description: str) -> bool:
    return bool(_GENERIC_PDF_FIGURE_DESCRIPTION_PATTERN.match(description.strip()))


_LEP_ENTRY_PATTERN = re.compile(r"(?:LIST OF EFFECTIVE PAGES|\bPage\s+[A-Z0-9.\-/]+)", re.IGNORECASE)


_HEADING_LINE_PATTERN = re.compile(
    r"^(?:"
    r"\d+(?:[.．]\d+)*(?:[.．、)]|\s)|"
    r"[一二三四五六七八九十百千]+、|"
    r"第\s*(?:\d+(?:[.．-]\d+)*|[一二三四五六七八九十百千]+)\s*[章节条款]"
    r")[\s\u3000]*\S"
)

_STRUCTURAL_ITEM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"^\s*第\s*(?:\d+(?:[.．-]\d+)*|[一二三四五六七八九十百千]+)\s*[章节条款](?:\s+|$)"
    ),
    re.compile(r"^\s*[一二三四五六七八九十百千]+、\s*\S"),
    re.compile(r"^\s*\d+(?:[.．]\d+)+(?:[.．、)]?\s+)\S"),
    re.compile(r"^\s*\d+[.．、]\s*\S"),
    re.compile(r"^\s*\d+\s+[\u3400-\u9fff]\S*"),
    re.compile(r"^\s*\([a-zA-Z]\)\s"),
    re.compile(r"^\s*\(\d+\)\s"),
    re.compile(r"^\s*\d+[）)]\s*"),
    re.compile(
        r"^\s*(?:NOTE|WARNING|CAUTION|Note|Warning|Caution|注意|警告|小心)\s*[:：]"
    ),
)

_INLINE_STRUCTURAL_MARKER_PATTERN = re.compile(
    r"(?:\(\d+\)|\([A-Za-z]\))"
)


# TOC entry terminator: dot leaders (>=2 runs of dots separated by whitespace)
# followed by a page number OR a status token like "Not applicable"/"N/A"/"TBD".
# Used to split a single paragraph/line into multiple TOC entries even when
# entries share one line separated only by spaces.
_TOC_ENTRY_TERMINATOR = re.compile(
    r"(?:\.\s*){2,}\s*(?:\d+|(?:[A-Z]-?\d+|[A-Z]?\d+)(?:[-./][A-Z0-9]+)*|[IVXLCDM]{1,7}|Not\s+applicable|N/A|TBD)\b",
    re.IGNORECASE,
)

_TABLE_COLUMN_HEADER_PATTERN = re.compile(
    r"^\s*Index\s+Name\s+P/N\s+or\s+Type\s+Manufacturer\s*$",
    re.IGNORECASE,
)

_TABLE_NOTE_PATTERN = re.compile(r"^\s*NOTE\s*[:：]", re.IGNORECASE)

_FIGURE_CAPTION_LABEL_PATTERN = re.compile(
    r"^\s*(?:(?:FIG(?:URE)?\.?|ILLUSTRATION|IMAGE|PHOTO)\s*(?:NO\.?|NUMBER|#)?\s*[A-Za-z]?\d+(?:[.-]\d+)*(?:\s*[A-Za-z])?|图\s*[A-Za-z0-9一二三四五六七八九十]+(?:[.-]\d+)*(?:\s*[A-Za-z])?)\s*[:.)\]-]?\s*$",
    re.IGNORECASE,
)

_LOWERCASE_WORD_PATTERN = re.compile(r"\b[a-z]{3,}\b")

_HIGHLIGHTS_HEADER_PATTERN = re.compile(
    r"CHAPTER/Section/Page\s+Description of Change(?:\s+Check)?",
    re.IGNORECASE,
)

_HIGHLIGHTS_CHANGE_START_PATTERN = re.compile(
    r"^\s*(?:Changed|Added|Updated|Corrected|Revised|Removed|This page is identified|The pages of this Repair are identified)\b",
    re.IGNORECASE,
)

_HIGHLIGHTS_PAGE_REF_PATTERN = re.compile(r"\bPages?\s+\d", re.IGNORECASE)

_PDF_CHINESE_STRUCTURAL_HEADING_PATTERN = re.compile(
    r"^\s*(?P<number>第\s*(?P<ordinal>\d+(?:[.\-]\d+)*|[一二三四五六七八九十百千]+)\s*"
    r"(?P<kind>[章节条款]))(?:\s+|$)(?P<title>[^\n]*)",
)
_PDF_CHINESE_ENUM_HEADING_PATTERN = re.compile(
    r"^\s*(?P<number>[一二三四五六七八九十百千]+)[、.]\s*(?P<title>[^\n]+)"
)
_PDF_ENGLISH_STRUCTURAL_HEADING_PATTERN = re.compile(
    r"^\s*(?P<kind>CHAPTER|SECTION)\s+(?P<number>[A-Z0-9IVXLCDM.-]+)"
    r"(?:\s*[-:：.]?\s*)(?P<title>[^\n]*)",
    re.IGNORECASE,
)
_PDF_APPENDIX_HEADING_PATTERN = re.compile(
    r"^\s*(?P<kind>附录|附件|APPENDIX|ANNEX)\s*(?P<number>[A-Z0-9一二三四五六七八九十]*)"
    r"(?:\s*[-:：.]?\s*)(?P<title>[^\n]*)",
    re.IGNORECASE,
)
_PDF_NUMBERED_HEADING_PATTERN = re.compile(
    r"^\s*(?P<number>\d+(?:\.\d+)*)(?P<separator>[.)、]|\s+)\s*(?P<title>[^\n]+)"
)
_PDF_TOC_HEADING_PATTERN = re.compile(
    r"^\s*(?:目录|目次|CONTENTS?|TABLE\s+OF\s+CONTENTS)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_PDF_TOC_PAGE_PREFIX_PATTERN = re.compile(
    r"^\s*(?:目录|目次|CONTENTS?|TABLE\s+OF\s+CONTENTS)(?:\s+|$)",
    re.IGNORECASE,
)


@dataclass(slots=True, frozen=True)
class _PdfStructuralHeading:
    semantic_role: str
    section_no: str
    normalized_title: str
    heading_level: int


def _english_title_like(value: str) -> bool:
    words = re.findall(r"[A-Za-z][A-Za-z0-9'/-]*", value)
    if not words:
        return False
    if value.rstrip().endswith((".", "?", "!", ";")):
        return False
    uppercase_ratio = sum(1 for char in value if char.isupper()) / max(
        1, sum(1 for char in value if char.isalpha())
    )
    title_case_ratio = sum(1 for word in words if word[:1].isupper()) / len(words)
    return uppercase_ratio >= 0.7 or title_case_ratio >= 0.7 or len(words) <= 3


def _infer_pdf_structural_heading(paragraph: str) -> _PdfStructuralHeading | None:
    """Infer a generic section/clause heading from the paragraph's first line.

    PDF extractors commonly attach the body text to a numbered heading.  The
    first line is therefore the only part used for hierarchy metadata, while
    the full paragraph remains the KnowledgeUnit text.
    """

    first_line = str(paragraph or "").splitlines()[0].strip() if str(paragraph or "").strip() else ""
    first_line = unicodedata.normalize("NFKC", first_line)
    first_line = _normalize_inline_whitespace(first_line)
    if not first_line or len(first_line) > 120 or _TOC_ENTRY_TERMINATOR.search(first_line):
        return None

    chinese = _PDF_CHINESE_STRUCTURAL_HEADING_PATTERN.match(first_line)
    if chinese is not None:
        kind = str(chinese.group("kind") or "")
        number = _normalize_inline_whitespace(chinese.group("number") or "")
        title = _normalize_inline_whitespace(chinese.group("title") or "")
        normalized_title = f"{number} {title}".strip()
        if kind == "章":
            role = SemanticRole.BODY_SECTION.value
            level = 1
        elif kind == "节":
            role = SemanticRole.BODY_SECTION.value
            level = 2
        else:
            role = SemanticRole.CLAUSE.value
            level = 2 if kind == "条" else 3
        return _PdfStructuralHeading(role, number, normalized_title, level)

    appendix = _PDF_APPENDIX_HEADING_PATTERN.match(first_line)
    if appendix is not None:
        kind = _normalize_inline_whitespace(appendix.group("kind") or "")
        number = _normalize_inline_whitespace(appendix.group("number") or "")
        title = _normalize_inline_whitespace(appendix.group("title") or "")
        section_no = f"{kind} {number}".strip()
        return _PdfStructuralHeading(
            SemanticRole.APPENDIX.value,
            section_no,
            f"{section_no} {title}".strip(),
            1,
        )

    english = _PDF_ENGLISH_STRUCTURAL_HEADING_PATTERN.match(first_line)
    if english is not None:
        kind = str(english.group("kind") or "").upper()
        number = str(english.group("number") or "").upper()
        title = _normalize_inline_whitespace(english.group("title") or "")
        section_no = f"{kind} {number}".strip()
        return _PdfStructuralHeading(
            SemanticRole.BODY_SECTION.value,
            section_no,
            f"{section_no} {title}".strip(),
            1 if kind == "CHAPTER" else 2,
        )

    chinese_enum = _PDF_CHINESE_ENUM_HEADING_PATTERN.match(first_line)
    if chinese_enum is not None:
        number = str(chinese_enum.group("number") or "")
        title = _normalize_inline_whitespace(chinese_enum.group("title") or "")
        if title and not re.search(r"[。；;]", title):
            return _PdfStructuralHeading(
                SemanticRole.BODY_SECTION.value,
                number,
                f"{number}、{title}".strip(),
                1,
            )

    numbered = _PDF_NUMBERED_HEADING_PATTERN.match(first_line)
    if numbered is None:
        return None
    number = str(numbered.group("number") or "")
    separator = str(numbered.group("separator") or "")
    title = _normalize_inline_whitespace(numbered.group("title") or "")
    if not title or re.search(r"[。；;]", title):
        return None
    if separator == "." and re.match(r"^[A-Z0-9]+\.\d+\s+\S", title, re.IGNORECASE):
        # Codes such as ``145.A.30`` are handled by the generic clause
        # matcher below; do not truncate them to a false top-level section.
        return None
    is_chinese_title = re.search(r"[\u3400-\u9fff]", title) is not None
    if "." not in number and separator.isspace():
        if not is_chinese_title or title.startswith("年") or len(title) > 40:
            return None
    if "." not in number and not is_chinese_title and not _english_title_like(title):
        return None
    role = SemanticRole.CLAUSE.value if "." in number else SemanticRole.BODY_SECTION.value
    return _PdfStructuralHeading(
        role,
        number,
        f"{number} {title}".strip(),
        number.count(".") + 1,
    )


def _split_toc_entries(
    paragraphs: list[str],
    *,
    min_entries_trigger: int = 3,
) -> list[str]:
    """Split paragraphs containing multiple TOC-style entries.

    A TOC entry is ``<title> <dot leaders> <page-or-status>``. Splitting is
    terminator-driven (not line-driven) so it correctly handles both:

    * multi-line paragraphs where each line is one entry joined by ``\\n``
    * single-line paragraphs where multiple entries share one physical line
      separated only by whitespace (common when pdfplumber packs a TOC page
      into one giant string).

    Non-numeric terminators ``Not applicable`` / ``N/A`` / ``TBD`` and
    non-decimal page markers (for example ``A-1`` / ``2-3`` / ``IV``) are
    also recognised because parts inventories and maintenance tables often
    use prefixed section pages.
    """
    if not paragraphs:
        return []

    result: list[str] = []
    for paragraph in paragraphs:
        matches = list(_TOC_ENTRY_TERMINATOR.finditer(paragraph))
        if len(matches) < min_entries_trigger:
            result.append(paragraph)
            continue

        segments: list[str] = []
        last_end = 0
        for match in matches:
            end = match.end()
            segment = paragraph[last_end:end].strip()
            if segment:
                segments.append(segment)
            last_end = end
        tail = paragraph[last_end:].strip()
        if tail:
            if segments:
                segments[-1] = segments[-1] + "\n" + tail
            else:
                segments.append(tail)
        result.extend(segments if segments else [paragraph])
    return result


def _is_highlights_page(paragraphs: Sequence[str]) -> bool:
    collapsed = [" ".join((paragraph or "").split()) for paragraph in paragraphs]
    return any("HIGHLIGHTS" in item.upper() for item in collapsed) and any(
        _HIGHLIGHTS_HEADER_PATTERN.search(item) for item in collapsed
    )


def _infer_semantic_role(
    paragraph: str,
    *,
    is_highlights_page: bool = False,
) -> str:
    stripped = paragraph.strip()
    if not stripped:
        return SemanticRole.PARAGRAPH.value
    upper = stripped.upper()
    if re.match(r"^(?:NOTE|注意)\s*[:：]", stripped, re.IGNORECASE):
        return SemanticRole.NOTE.value
    if re.match(r"^(?:WARNING|警告)\s*[:：]", stripped, re.IGNORECASE):
        return SemanticRole.WARNING.value
    if re.match(r"^(?:CAUTION|小心)\s*[:：]", stripped, re.IGNORECASE):
        return SemanticRole.CAUTION.value
    if re.match(r"^(?:DEFINITION|定义)\s*[:：]", stripped, re.IGNORECASE) or re.match(
        r"^[“\"']?[^。；;:：]{1,48}[”\"']?\s+(?:means|refers\s+to)\b",
        stripped,
        re.IGNORECASE,
    ):
        return SemanticRole.DEFINITION.value
    if re.match(r"^(?:PROCEDURE|程序|流程)\s*[:：]", stripped, re.IGNORECASE):
        return SemanticRole.PROCEDURE.value
    if re.match(
        r"^(?:STEP\s+\d+|步骤\s*[一二三四五六七八九十\d]+|第\s*[一二三四五六七八九十\d]+\s*步)\b",
        stripped,
        re.IGNORECASE,
    ):
        return SemanticRole.PROCEDURE_STEP.value
    if re.match(
        r"^(?:[-•·▪◦]\s+|[（(](?:\d+|[一二三四五六七八九十]+)[）)]\s*|\d+[）)]\s*)",
        stripped,
    ):
        return SemanticRole.LIST_ITEM.value
    structural_heading = _infer_pdf_structural_heading(stripped)
    if structural_heading is not None:
        return structural_heading.semantic_role
    if re.match(
        r"^(?:(?:[A-Z0-9]+\.)+[A-Z0-9]+|\d+(?:\.\d+){1,5})(?:[.、)])?\s+\S",
        stripped,
        re.IGNORECASE,
    ):
        return SemanticRole.CLAUSE.value
    if _TOC_ENTRY_TERMINATOR.search(stripped):
        return SemanticRole.TOC_ENTRY.value
    if "LIST OF EFFECTIVE PAGES" in upper or _LEP_ENTRY_PATTERN.search(stripped):
        return SemanticRole.LEP_ENTRY.value
    if is_highlights_page and not _HIGHLIGHTS_HEADER_PATTERN.search(stripped):
        if _HIGHLIGHTS_CHANGE_START_PATTERN.match(stripped) or _HIGHLIGHTS_PAGE_REF_PATTERN.search(stripped):
            return SemanticRole.HIGHLIGHTS_ENTRY.value
    return SemanticRole.PARAGRAPH.value


def _infer_page_type(
    *,
    page_number: int,
    roles: Sequence[str],
    full_text: str,
    has_title: bool,
) -> str:
    role_set = set(roles)
    normalized_text = full_text.lower()
    stripped_text = full_text.strip()
    if (
        SemanticRole.TOC_ENTRY.value in role_set
        or SemanticRole.LEP_ENTRY.value in role_set
        or _PDF_TOC_HEADING_PATTERN.search(full_text)
        or _PDF_TOC_PAGE_PREFIX_PATTERN.search(full_text)
    ):
        return "toc"
    if any(token in normalized_text for token in ("signature", "signed by", "approved by", "签字", "签名", "审批")):
        return "signature"
    if any(token in normalized_text for token in ("appendix", "annex", "附录")):
        return "appendix"
    if page_number == 1 and has_title and not stripped_text:
        return "cover"
    return "body"


def _resolve_request_enable_ocr(request: ParseRequest) -> bool | None:
    """Return the request-level OCR override.

    Three values are possible:
    - ``True``  – caller requested full-document OCR (``enable_ocr=true``).
    - ``False`` – caller explicitly disabled OCR (``enable_ocr=false``).
    - ``None``  – no override; use the parser's built-in bad-page detection
                  (equivalent to ``enable_ocr="auto"`` or omitted).
    """
    if "enable_ocr" not in request.options:
        return None
    value = request.options.get("enable_ocr")
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    # "auto" or any unrecognised string → defer to config-level bad-page detection
    if normalized == "auto":
        return None
    return bool(value)


def _resolve_request_parse_cache(request: ParseRequest) -> bool | None:
    """Return a request-scoped in-process parse-cache override.

    The direct option is intentionally accepted for tooling callers; the
    nested ``post_process`` form aligns with the parser configuration shape.
    ``False`` bypasses both cache reads and writes for this request.
    """
    if "parse_cache" in request.options:
        return _coerce_optional_bool(request.options.get("parse_cache"))
    post_process = request.options.get("post_process")
    if isinstance(post_process, Mapping) and "parse_cache" in post_process:
        return _coerce_optional_bool(post_process.get("parse_cache"))
    return None


def _resolve_request_ocr_cache(request: ParseRequest) -> bool | None:
    """Return a request-scoped page OCR-cache override.

    ``False`` keeps OCR behavior intact while bypassing the persistent cache;
    ``True`` enables the default persistent cache for this request.  Both
    forms are useful to distinguish cold and OCR-warm performance lanes.
    """
    if "ocr_cache" in request.options:
        return _coerce_optional_bool(request.options.get("ocr_cache"))
    post_process = request.options.get("post_process")
    if isinstance(post_process, Mapping) and "ocr_cache" in post_process:
        return _coerce_optional_bool(post_process.get("ocr_cache"))
    return None


def _resolve_request_dual_channel(request: ParseRequest) -> bool | None:
    post_process = request.options.get("post_process")
    if isinstance(post_process, Mapping) and "dual_channel" in post_process:
        return _coerce_optional_bool(post_process.get("dual_channel"))
    return None


def _resolve_request_layout_reading_order(request: ParseRequest) -> bool | None:
    post_process = request.options.get("post_process")
    if isinstance(post_process, Mapping) and "layout_reading_order" in post_process:
        return _coerce_optional_bool(post_process.get("layout_reading_order"))

    enrichment = request.options.get("enrichment")
    if isinstance(enrichment, Mapping):
        layout_reading_order = enrichment.get("layout_reading_order")
        if isinstance(layout_reading_order, Mapping) and "enabled" in layout_reading_order:
            return _coerce_optional_bool(layout_reading_order.get("enabled"))
    return None


def _uses_pdf_fast_text_profile(request: ParseRequest) -> bool:
    profile = str(request.options.get("profile") or "").strip().lower()
    return profile in {"large-pdf-catalog", "large-pdf-ledger"}


def _coerce_optional_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return bool(value)


def _split_structural_items(
    paragraphs: list[str],
    *,
    min_lines_trigger: int = 10,
    min_markers: int = 2,
) -> list[str]:
    """Secondary splitter for paragraphs containing numbered/labeled items.

    Some PDFs (typical maintenance manuals) emit structured lists with single
    line breaks instead of blank lines, so the blank-line splitter returns one
    giant paragraph per page. When a paragraph spans many lines and contains
    multiple structural markers (e.g. ``(a)``, ``(26)``, ``NOTE:``), split it
    at each marker boundary.
    """
    if not paragraphs:
        return []

    result: list[str] = []
    for paragraph in paragraphs:
        lines = paragraph.split("\n")
        if len(lines) < min_lines_trigger:
            result.append(paragraph)
            continue
        marker_indices = [
            idx
            for idx, line in enumerate(lines)
            if any(pattern.match(line) for pattern in _STRUCTURAL_ITEM_PATTERNS)
        ]
        if len(marker_indices) < min_markers:
            result.append(paragraph)
            continue

        segments: list[str] = []
        prev = 0
        for idx in marker_indices:
            if idx <= prev:
                continue
            segment = "\n".join(lines[prev:idx]).strip()
            if segment:
                segments.append(segment)
            prev = idx
        tail = "\n".join(lines[prev:]).strip()
        if tail:
            segments.append(tail)
        result.extend(segments if segments else [paragraph])
    return result


def _split_inline_structural_items(
    paragraphs: list[str],
    *,
    min_length_trigger: int = 120,
    min_markers: int = 2,
) -> list[str]:
    """Split long paragraphs on inline structural markers like ``(5)`` / ``(a)``.

    Some PDFs flatten nested procedures into a single paragraph even though the
    content is clearly itemized. This helper splits only long paragraphs that
    contain multiple plain structural markers, so connector references such as
    ``(2-160)`` are left untouched.
    """
    if not paragraphs:
        return []

    result: list[str] = []
    for paragraph in paragraphs:
        text = str(paragraph or "")
        if len(text) < min_length_trigger:
            result.append(paragraph)
            continue

        split_points: list[int] = []
        for match in _INLINE_STRUCTURAL_MARKER_PATTERN.finditer(text):
            start = match.start()
            if start == 0:
                continue
            if not text[start - 1].isspace():
                continue
            split_points.append(start)

        if len(split_points) < min_markers:
            result.append(paragraph)
            continue

        parts: list[str] = []
        prev = 0
        for split_index in split_points:
            part = text[prev:split_index].strip()
            if part:
                parts.append(part)
            prev = split_index
        tail = text[prev:].strip()
        if tail:
            parts.append(tail)
        result.extend(parts if len(parts) >= min_markers + 1 else [paragraph])
    return result


def _strip_repeated_headers_footers(
    pages: list[str],
    *,
    threshold: float = 0.5,
    head_n: int = 3,
    tail_n: int = 3,
    min_line_len: int = 4,
) -> list[str]:
    """Remove header/footer lines that repeat on >= threshold fraction of non-empty pages.

    Mirrors jobcard.backend.pdf_parser._strip_repeated_headers_footers to keep behaviour
    consistent across the two parsing pipelines.
    """
    if len(pages) < 3:
        return list(pages)
    non_empty_count = sum(1 for page in pages if page.strip())
    if non_empty_count < 3:
        return list(pages)
    min_count = max(2, int(non_empty_count * threshold))

    head_counter: dict[str, int] = {}
    tail_counter: dict[str, int] = {}
    for page_text in pages:
        if not page_text.strip():
            continue
        lines = [line.strip() for line in page_text.split("\n") if line.strip()]
        if not lines:
            continue
        for line in set(lines[:head_n]):
            if len(line) >= min_line_len:
                head_counter[line] = head_counter.get(line, 0) + 1
        for line in set(lines[-tail_n:]):
            if len(line) >= min_line_len:
                tail_counter[line] = tail_counter.get(line, 0) + 1

    hf_lines: set[str] = set()
    for line, count in head_counter.items():
        if count >= min_count:
            hf_lines.add(line)
    for line, count in tail_counter.items():
        if count >= min_count:
            hf_lines.add(line)
    if not hf_lines:
        return list(pages)

    cleaned: list[str] = []
    for page_text in pages:
        lines = page_text.split("\n")
        filtered = [line for line in lines if line.strip() not in hf_lines]
        cleaned.append("\n".join(filtered).strip())
    return cleaned


def _merge_short_blocks(
    paragraphs: list[str],
    *,
    min_length: int = 10,
) -> list[str]:
    """Merge blocks shorter than ``min_length`` characters into an adjacent block.

    Heading-like tokens (numbered or all-caps short lines) are preserved as-is because
    they carry semantic structure. Other very short fragments usually come from PDF
    extraction artefacts (stray numbers, isolated letters) and inflate the very-short
    block ratio without contributing information.
    """
    if len(paragraphs) <= 1:
        return list(paragraphs)

    merged: list[str] = []
    for paragraph in paragraphs:
        stripped = paragraph.strip()
        if not stripped:
            continue
        if len(stripped) >= min_length or _looks_heading_like(stripped):
            merged.append(paragraph)
            continue
        if merged:
            merged[-1] = merged[-1] + "\n" + paragraph
        else:
            merged.append(paragraph)
    return merged


def _merge_figure_caption_paragraphs(paragraphs: list[str]) -> list[str]:
    """Keep figure labels adjacent to their caption body.

    Some PDF extraction paths emit a figure label (for example ``Figure 3-1.``)
    as a standalone paragraph and move the caption text to the next paragraph.
    Merge only this narrow pattern to avoid perturbing regular narrative flow.
    """

    if len(paragraphs) <= 1:
        return list(paragraphs)

    merged: list[str] = []
    index = 0
    while index < len(paragraphs):
        current = paragraphs[index]
        current_stripped = current.strip()
        if (
            index + 1 < len(paragraphs)
            and _FIGURE_CAPTION_LABEL_PATTERN.match(current_stripped)
        ):
            following = paragraphs[index + 1]
            following_stripped = following.strip()
            following_first_line = following_stripped.splitlines()[0] if following_stripped else ""
            if (
                following_stripped
                and not _FIGURE_CAPTION_LABEL_PATTERN.match(following_stripped)
                and not _looks_heading_like(" ".join(following_stripped.split()))
                and not _TOC_ENTRY_TERMINATOR.search(following_stripped)
                and not _TABLE_COLUMN_HEADER_PATTERN.match(following_first_line)
                and not _TABLE_NOTE_PATTERN.match(following_first_line)
                and not any(pattern.match(following_first_line) for pattern in _STRUCTURAL_ITEM_PATTERNS)
            ):
                merged.append(current.rstrip() + "\n" + following.lstrip())
                index += 2
                continue
        merged.append(current)
        index += 1
    return merged


def _merge_table_continuations(paragraphs: list[str]) -> list[str]:
    """Merge continuation fragments on tabular pages back into their owning row.

    pypdf sometimes emits one logical table row as several paragraphs: a row-start
    block containing the item description, then one or more manufacturer/address
    blocks. Restrict this merge to pages that explicitly carry the canonical tools
    table column header so we do not accidentally collapse ordinary narrative text.
    """
    if len(paragraphs) <= 4:
        return list(paragraphs)

    collapsed_paragraphs = [" ".join(paragraph.split()) for paragraph in paragraphs]
    if not any(
        _TABLE_COLUMN_HEADER_PATTERN.match(collapsed)
        for collapsed in collapsed_paragraphs
    ):
        return list(paragraphs)

    merged: list[str] = []
    seen_table_header = False
    for paragraph, collapsed in zip(paragraphs, collapsed_paragraphs, strict=False):
        stripped = paragraph.strip()
        if not stripped:
            continue
        if not seen_table_header:
            merged.append(paragraph)
            if _TABLE_COLUMN_HEADER_PATTERN.match(collapsed):
                seen_table_header = True
            continue
        if _TABLE_NOTE_PATTERN.match(stripped):
            merged.append(paragraph)
            continue
        if _looks_table_row_start(collapsed):
            merged.append(paragraph)
            continue
        if merged and not _TABLE_NOTE_PATTERN.match(merged[-1].strip()):
            merged[-1] = merged[-1] + "\n" + paragraph
        else:
            merged.append(paragraph)
    return merged


def _merge_highlights_entries(paragraphs: list[str]) -> list[str]:
    """Merge over-split entries on HIGHLIGHTS / change-log pages.

    These pages typically follow a two-column pattern: a page reference anchor
    plus one or more change-description fragments. pypdf can emit them as
    several small paragraphs (for example, ``Pages 505 and 506`` followed by
    ``Changed to ...``). Restrict this merge to explicit HIGHLIGHTS pages so
    the heuristic cannot affect normal narrative content.
    """
    if len(paragraphs) <= 2:
        return list(paragraphs)

    collapsed_paragraphs = [" ".join(paragraph.split()) for paragraph in paragraphs]
    if not any("HIGHLIGHTS" in collapsed.upper() for collapsed in collapsed_paragraphs):
        return list(paragraphs)
    if not any(_HIGHLIGHTS_HEADER_PATTERN.search(collapsed) for collapsed in collapsed_paragraphs):
        return list(paragraphs)

    merged: list[str] = []
    for paragraph, collapsed in zip(paragraphs, collapsed_paragraphs, strict=False):
        if not merged:
            merged.append(paragraph)
            continue
        previous = " ".join(merged[-1].split())
        if _should_merge_highlights_fragment(previous, collapsed):
            merged[-1] = merged[-1] + "\n" + paragraph
        else:
            merged.append(paragraph)
    return merged


def _should_merge_highlights_fragment(previous: str, current: str) -> bool:
    if _HIGHLIGHTS_HEADER_PATTERN.search(previous):
        return False
    if _HIGHLIGHTS_HEADER_PATTERN.search(current):
        return False

    current_starts_change = _HIGHLIGHTS_CHANGE_START_PATTERN.match(current) is not None
    previous_starts_change = _HIGHLIGHTS_CHANGE_START_PATTERN.match(previous) is not None
    previous_page_ref_count = _count_highlights_page_refs(previous)
    current_page_ref_count = _count_highlights_page_refs(current)
    previous_lower = previous.lstrip().lower()
    current_lower = current.lstrip().lower()

    if _looks_highlights_anchor_only(previous) and current_starts_change:
        return True
    if previous_starts_change and current_starts_change:
        if (
            previous_lower.startswith("added ")
            and current_lower.startswith("added ")
            and previous_page_ref_count == 1
            and current_page_ref_count == 1
        ):
            return True
        if current_page_ref_count == 0 and previous_page_ref_count >= 1:
            return True
    return False


def _looks_highlights_anchor_only(text: str) -> bool:
    stripped = text.strip()
    if _HIGHLIGHTS_HEADER_PATTERN.search(stripped):
        return False
    if _HIGHLIGHTS_CHANGE_START_PATTERN.match(stripped):
        return False
    return _count_highlights_page_refs(stripped) >= 1 and len(stripped) <= 80


def _count_highlights_page_refs(text: str) -> int:
    return len(_HIGHLIGHTS_PAGE_REF_PATTERN.findall(text))


def _looks_table_row_start(text: str) -> bool:
    stripped = text.strip()
    if not stripped or len(stripped) < 24:
        return False
    if _TABLE_COLUMN_HEADER_PATTERN.match(stripped) or _TABLE_NOTE_PATTERN.match(stripped):
        return False
    leading_window = stripped[:20]
    if re.search(r"\b[A-Z]\b", leading_window) is None:
        return False
    return len(_LOWERCASE_WORD_PATTERN.findall(stripped)) >= 2


def _looks_heading_like(text: str) -> bool:
    stripped = text.strip()
    if not stripped or "\n" in stripped or len(stripped) > 80:
        return False
    letters = [ch for ch in stripped if ch.isalpha()]
    if letters:
        upper_ratio = sum(1 for ch in letters if ch.isupper()) / len(letters)
        if upper_ratio >= 0.8 and len(stripped) >= 3:
            return True
    if _HEADING_LINE_PATTERN.match(stripped + " "):
        return True
    return False


def _load_pdf_reader():
    try:
        from pypdf import PdfReader  # type: ignore

        return PdfReader
    except ImportError:
        try:
            from PyPDF2 import PdfReader  # type: ignore

            return PdfReader
        except ImportError as exc:
            raise RuntimeError("pypdf or PyPDF2 is required for pdf-text parser") from exc


def _load_pymupdf4llm():
    try:
        return importlib.import_module("pymupdf4llm")
    except ImportError as exc:
        raise RuntimeError("pymupdf4llm is required for pymupdf4llm-local parser") from exc


def _pymupdf4llm_to_markdown(
    module: Any,
    file_path: str,
    *,
    page_chunks: bool,
    options: Mapping[str, Any] | None = None,
) -> Any:
    to_markdown = getattr(module, "to_markdown", None)
    if not callable(to_markdown):
        raise RuntimeError("pymupdf4llm.to_markdown is required for pymupdf4llm-local parser")
    kwargs = dict(options or {})
    kwargs["page_chunks"] = bool(page_chunks)
    try:
        signature = inspect.signature(to_markdown)
    except (TypeError, ValueError):
        signature = None
    if signature is not None:
        accepts_kwargs = any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in signature.parameters.values()
        )
        if not accepts_kwargs:
            kwargs = {
                key: value
                for key, value in kwargs.items()
                if key in signature.parameters
            }
    return to_markdown(file_path, **kwargs)


def _load_docling_document_converter() -> tuple[Any, str | None]:
    _prepare_docling_parse_import_path()
    try:
        docling_module = importlib.import_module("docling")
        converter_module = importlib.import_module("docling.document_converter")
    except ImportError as exc:
        raise RuntimeError("docling is required for docling-local parser") from exc
    converter_cls = getattr(converter_module, "DocumentConverter", None)
    if converter_cls is None:
        raise RuntimeError("docling.document_converter.DocumentConverter is required for docling-local parser")
    return converter_cls, getattr(docling_module, "__version__", None)


def _build_docling_converter(
    converter_cls: Any,
    *,
    pipeline_options: Mapping[str, Any] | None = None,
) -> Any:
    """Build a Docling converter with optional PDF pipeline tuning.

    The default adapter path intentionally calls ``DocumentConverter()`` with
    no arguments.  Candidate-only performance experiments can opt into the
    documented PDF pipeline switches without affecting DOCX conversion or the
    production route.  Unknown keys are filtered by ``DoclingParser`` before
    this helper is reached, while Pydantic validates values supported by the
    installed Docling release.
    """
    options = dict(pipeline_options or {})
    if not options:
        return converter_cls()
    try:
        from docling.datamodel.base_models import InputFormat
        try:
            from docling.datamodel.pipeline_options import ThreadedPdfPipelineOptions
        except ImportError:
            # Older supported Docling releases expose the same core switches
            # on PdfPipelineOptions but do not yet ship the threaded subclass.
            from docling.datamodel.pipeline_options import (
                PdfPipelineOptions as ThreadedPdfPipelineOptions,
            )
        from docling.document_converter import PdfFormatOption

        declared_fields = getattr(ThreadedPdfPipelineOptions, "model_fields", None)
        if isinstance(declared_fields, Mapping):
            options = {
                key: value
                for key, value in options.items()
                if key in declared_fields
            }
        pdf_options = ThreadedPdfPipelineOptions(**options)
        return converter_cls(
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=pdf_options),
            }
        )
    except (ImportError, TypeError, ValueError) as exc:
        raise RuntimeError("invalid docling PDF pipeline options") from exc


_DOCLING_PARSE_RUNTIME_DIR: Path | None = None


def _path_is_ascii(value: str | Path) -> bool:
    try:
        str(value).encode("ascii")
    except UnicodeEncodeError:
        return False
    return True


def _module_path(module: Any) -> Path | None:
    raw_path = getattr(module, "__file__", None)
    if not raw_path:
        return None
    try:
        # Do not call ``resolve`` here: resolving a Windows junction would
        # turn the intentionally ASCII import path back into the original
        # Unicode target and cause needless module purges on every parse.
        return Path(os.path.abspath(str(raw_path)))
    except (OSError, TypeError, ValueError):
        return Path(str(raw_path))


def _purge_docling_parse_modules() -> None:
    """Drop a previously imported Unicode-path extension before re-importing it.

    ``docling-parse`` discovers its native resource directory from the loaded
    extension module path.  If it was imported before the ASCII junction below
    was installed, retaining that module would keep the broken resource path.
    """
    for name in tuple(sys.modules):
        if name == "docling_parse" or name.startswith("docling_parse."):
            sys.modules.pop(name, None)


def _purge_docling_modules() -> None:
    """Drop Docling modules that may retain references to the old extension."""
    for name in tuple(sys.modules):
        if name == "docling" or name.startswith("docling."):
            sys.modules.pop(name, None)


def _prepare_docling_parse_import_path() -> None:
    """Make docling-parse resources reachable on Windows Unicode workspaces.

    The Windows ``docling-parse`` extension used by the optional Docling
    provider currently opens bundled glyph resources through a narrow path.  A
    project installed beneath a non-ASCII directory can therefore fail with a
    misleading ``additional.dat does not exist`` error even though the file is
    present.  Importing the package through an ASCII directory junction keeps
    the native extension path ASCII while preserving the original install.

    This is deliberately lazy and only runs when the installed package path is
    non-ASCII.  Linux/macOS and already-ASCII environments take the no-op path.
    """
    global _DOCLING_PARSE_RUNTIME_DIR
    if os.name != "nt":
        return

    loaded = sys.modules.get("docling_parse")
    loaded_path = _module_path(loaded) if loaded is not None else None
    if loaded_path is not None and _path_is_ascii(loaded_path):
        return

    try:
        spec = importlib.util.find_spec("docling_parse")
    except (ImportError, AttributeError, ValueError):
        return
    locations = getattr(spec, "submodule_search_locations", None) if spec else None
    if not locations:
        return
    package_path = Path(next(iter(locations)))
    if _path_is_ascii(package_path):
        return

    if _DOCLING_PARSE_RUNTIME_DIR is None:
        temp_root = Path(tempfile.gettempdir())
        if not _path_is_ascii(temp_root):
            temp_root = Path(os.environ.get("SystemDrive", "C:")) / "parsecore-runtime"
        digest = hashlib.sha256(str(package_path).encode("utf-8")).hexdigest()[:12]
        runtime_dir = temp_root / f"parsecore-docling-{digest}"
        runtime_dir.mkdir(parents=True, exist_ok=True)
        junction_path = runtime_dir / "docling_parse"
        if not junction_path.exists() and not junction_path.is_symlink():
            try:
                result = subprocess.run(
                    [
                        "cmd",
                        "/d",
                        "/c",
                        f'mklink /J "{junction_path}" "{package_path}"',
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                if result.returncode != 0:
                    raise OSError(result.stderr.strip() or "mklink_failed")
            except (OSError, subprocess.SubprocessError):
                # Junction creation is privilege-free on normal Windows
                # volumes, but a hardened environment may reject it.  A
                # one-time copy is slower and larger, yet keeps the provider
                # usable without weakening the default route safety.
                shutil.copytree(package_path, junction_path, dirs_exist_ok=True)
        _DOCLING_PARSE_RUNTIME_DIR = runtime_dir

    # ``docling.document_converter`` may already have imported and retained a
    # reference to the Unicode-path extension.  Purge both namespaces before
    # the next import so the converter binds to the ASCII junction as well.
    if loaded_path is not None:
        _purge_docling_modules()
    _purge_docling_parse_modules()
    runtime_path = str(_DOCLING_PARSE_RUNTIME_DIR)
    if runtime_path not in sys.path:
        sys.path.insert(0, runtime_path)


def _docling_convert(
    converter: Any,
    file_path: str,
    *,
    page_range: tuple[int, int] | None,
    max_num_pages: int | None,
    max_file_size: int | None,
    raises_on_error: bool,
) -> Any:
    kwargs: dict[str, Any] = {}
    if page_range is not None:
        kwargs["page_range"] = page_range
    if max_num_pages is not None:
        kwargs["max_num_pages"] = max_num_pages
    if max_file_size is not None:
        kwargs["max_file_size"] = max_file_size
    if not raises_on_error:
        kwargs["raises_on_error"] = False
    convert = getattr(converter, "convert", None)
    if not callable(convert):
        raise RuntimeError("docling DocumentConverter.convert is required for docling-local parser")
    if not kwargs:
        return convert(file_path)
    try:
        return convert(file_path, **kwargs)
    except TypeError:
        return convert(file_path)


def _normalize_docling_page_range(value: Any) -> tuple[int, int] | None:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return None
    raw = list(value)
    if len(raw) != 2:
        return None
    try:
        start = int(raw[0])
        end = int(raw[1])
    except (TypeError, ValueError):
        return None
    if start < 1 or end < start:
        return None
    return (start, end)


def _positive_int_or_none(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _normalize_docling_pages(conversion_result: Any) -> list[tuple[int, str]]:
    for container in (conversion_result, getattr(conversion_result, "document", None)):
        page_chunks = _normalize_docling_page_container(container)
        if page_chunks:
            return page_chunks
    document = getattr(conversion_result, "document", conversion_result)
    markdown = _docling_document_markdown(document)
    return _normalize_pymupdf4llm_pages(markdown)


def _normalize_docling_page_container(container: Any) -> list[tuple[int, str]]:
    page_items = _docling_page_items(container)
    if not page_items:
        return []
    pages: list[tuple[int, str]] = []
    for fallback_page, item in enumerate(page_items, start=1):
        markdown = _docling_page_markdown(item)
        if not markdown:
            continue
        page_number = _docling_page_number(item, default=fallback_page)
        pages.append((page_number, markdown))
    return pages


def _docling_page_items(container: Any) -> list[Any]:
    if container is None:
        return []
    raw_pages = container.get("pages") if isinstance(container, Mapping) else getattr(container, "pages", None)
    if isinstance(raw_pages, Mapping):
        return list(raw_pages.values())
    if isinstance(raw_pages, Sequence) and not isinstance(raw_pages, (str, bytes, bytearray)):
        return list(raw_pages)
    return []


def _docling_page_number(item: Any, *, default: int) -> int:
    if isinstance(item, Mapping):
        page_value = item.get("page_no", item.get("page_number", item.get("page")))
    else:
        page_value = (
            getattr(item, "page_no", None)
            or getattr(item, "page_number", None)
            or getattr(item, "page", None)
        )
    return _coerce_page_number(page_value, default=default)


def _docling_page_markdown(item: Any) -> str:
    if item is None:
        return ""
    if isinstance(item, Mapping):
        direct = item.get("markdown") or item.get("text") or item.get("content")
        if direct:
            return str(direct).strip()
        exporter = item.get("export_to_markdown")
        if callable(exporter):
            return str(exporter()).strip()
        return ""
    exporter = getattr(item, "export_to_markdown", None)
    if callable(exporter):
        return str(exporter()).strip()
    for attr in ("markdown", "text", "content"):
        value = getattr(item, attr, None)
        if value:
            return str(value).strip()
    return ""


def _docling_document_object(conversion_result: Any) -> Any | None:
    """The structured document, when the converter exposes one.

    Docling returns a ``DoclingDocument`` whose items carry their own level,
    table grid, inline formatting and provenance.  Going through Markdown instead
    throws the parts Markdown cannot express away -- merged table cells, underline
    and superscript runs -- and then the grid has to be guessed back from text.
    """

    for candidate in (getattr(conversion_result, "document", None), conversion_result):
        if candidate is not None and callable(getattr(candidate, "iterate_items", None)):
            return candidate
    return None


def _docling_item_label(item: Any) -> str:
    label = getattr(item, "label", None)
    value = getattr(label, "value", label)
    return str(value or "").strip().lower()


def _docling_item_provenance(item: Any) -> tuple[int | None, tuple[float, float, float, float] | None]:
    """Page number and bbox of an item, when the backend provides them."""

    prov = getattr(item, "prov", None)
    if isinstance(prov, Mapping):
        prov = [prov]
    for entry in prov or ():
        if isinstance(entry, Mapping):
            page_value = entry.get("page_no")
            bbox_value = entry.get("bbox")
        else:
            page_value = getattr(entry, "page_no", None)
            bbox_value = getattr(entry, "bbox", None)
        page_number = _coerce_page_number(page_value, default=0) or None
        bbox = _docling_bbox(bbox_value)
        if page_number is not None or bbox is not None:
            return page_number, bbox
    return None, None


def _docling_bbox(value: Any) -> tuple[float, float, float, float] | None:
    if value is None:
        return None
    to_tuple = getattr(value, "to_tuple", None)
    if callable(to_tuple):
        try:
            value = to_tuple()
        except Exception:
            return None
    if isinstance(value, Mapping):
        try:
            left = float(value.get("l", value.get("left", value.get("x0"))))
            top = float(value.get("t", value.get("top", value.get("y0"))))
            right = float(value.get("r", value.get("right", value.get("x1"))))
            bottom = float(value.get("b", value.get("bottom", value.get("y1"))))
        except (TypeError, ValueError):
            return None
        return (min(left, right), min(top, bottom), max(left, right), max(top, bottom))
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        try:
            numbers = [float(item) for item in value]
        except (TypeError, ValueError):
            return None
        if len(numbers) >= 4:
            x0, y0, x1, y1 = numbers[:4]
            return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
    return None


def _docling_table_payload(item: Any) -> dict[str, Any]:
    """Table metadata in the same shape the Word and PDF paths publish.

    The cells keep their grid position and span, the flat rows and the rendered
    text are derived from them through :mod:`parsecore.tables`, so a merged cell
    from docling reaches the reader exactly like one read from ``w:gridSpan``.
    """

    data = getattr(item, "data", None)
    if data is None:
        return {}
    row_count = int(getattr(data, "num_rows", 0) or 0)
    col_count = int(getattr(data, "num_cols", 0) or 0)
    records: list[dict[str, Any]] = []
    header_rows = 0
    for cell in getattr(data, "table_cells", None) or ():
        try:
            row = int(getattr(cell, "start_row_offset_idx", 0) or 0)
            column = int(getattr(cell, "start_col_offset_idx", 0) or 0)
        except (TypeError, ValueError):
            continue
        row_span = max(1, int(getattr(cell, "row_span", 1) or 1))
        col_span = max(1, int(getattr(cell, "col_span", 1) or 1))
        origin = f"{row}.{column}"
        records.append(
            {
                "row_index": row,
                "col_index": column,
                "text": str(getattr(cell, "text", "") or "").strip(),
                "row_span": row_span,
                "col_span": col_span,
                "continuation": False,
                "origin": origin,
            }
        )
        for extra_row in range(row, row + row_span):
            for extra_col in range(column, column + col_span):
                if (extra_row, extra_col) == (row, column):
                    continue
                records.append(
                    {
                        "row_index": extra_row,
                        "col_index": extra_col,
                        "text": "",
                        "row_span": 1,
                        "col_span": 1,
                        "continuation": True,
                        "origin": origin,
                    }
                )
        if bool(getattr(cell, "column_header", False)) and row == header_rows:
            header_rows = row + 1
    if not records:
        for row_index, row_cells in enumerate(getattr(data, "grid", None) or ()):
            for col_index, cell in enumerate(row_cells or ()):
                records.append(
                    {
                        "row_index": row_index,
                        "col_index": col_index,
                        "text": str(getattr(cell, "text", cell) or "").strip(),
                        "row_span": 1,
                        "col_span": 1,
                        "continuation": False,
                        "origin": f"{row_index}.{col_index}",
                    }
                )
    if not records:
        return {}
    grid = grid_from_cells(records)
    rows = grid.rows()
    payload: dict[str, Any] = {
        "cells": rows,
        "table_cells": [cell.as_payload() for cell in grid.cells],
        "rows": row_count or grid.row_count,
        "cols": col_count or grid.column_count,
        "header_rows": header_rows or (1 if rows else 0),
    }
    merges = grid.merged_cells()
    if merges:
        payload["merged_cells"] = merges
        payload["header_values"] = grid.header_values(payload["header_rows"])
    return payload


def _build_docling_provider_blocks(
    conversion_result: Any,
    *,
    request: ParseRequest,
    provider_name: str,
    provider_version: Any,
    source_kind: str = "docling_structure",
) -> list[Block] | None:
    """Map docling's items straight to blocks, or ``None`` when it has no structure."""

    document = _docling_document_object(conversion_result)
    if document is None:
        return None
    try:
        items = list(document.iterate_items())
    except Exception:
        return None
    if not items:
        return None

    display_name = str(getattr(document, "name", "") or "")
    if not display_name or display_name in {Path(request.file_path).name, Path(request.file_path).stem}:
        display_name = source_title(request)
    blocks: list[Block] = [
        Block(
            block_id=f"{request.doc_id}-title",
            doc_id=request.doc_id,
            type=BlockType.TITLE,
            content=display_name,
            metadata=_provider_metadata(
                {
                    "page": 1,
                    "page_kind": "logical",
                    "page_type": "body",
                    "kind": BlockType.TITLE.value,
                    "semantic_role": SemanticRole.TITLE.value,
                    "source_kind": source_kind,
                },
                parser_name=provider_name,
                provider_version=provider_version,
            ),
        )
    ]
    position = 1
    table_index_by_page: dict[int, int] = {}
    for item, level in items:
        label = _docling_item_label(item)
        page_number, bbox = _docling_item_provenance(item)
        page_value = page_number or 1
        text = str(getattr(item, "text", "") or "").strip()
        metadata: dict[str, Any] = _provider_metadata(
            {
                "page": page_value,
                "page_type": "body",
                "position": position,
                "source_kind": source_kind,
                "docling_label": label or type(item).__name__,
            },
            parser_name=provider_name,
            provider_version=provider_version,
        )
        if page_number is None:
            # Docling reports no page for formats without physical pages (Word);
            # saying so keeps the number from being read as page evidence.
            metadata["page_kind"] = "logical"
        if bbox is not None:
            metadata["bbox"] = bbox
        try:
            item_level = int(level)
        except (TypeError, ValueError):
            item_level = 0
        if item_level > 0:
            metadata["heading_level"] = item_level

        block_type: BlockType | None = None
        content = text
        if label in {"title", "section_header"} and text:
            # Word and PDF headings are TITLE blocks carrying their level and role;
            # docling's label decides whether it is the document title or a section
            # heading, and the level comes from the structure.
            block_type = BlockType.TITLE
            metadata["semantic_role"] = (
                SemanticRole.TITLE.value
                if label == "title"
                else SemanticRole.BODY_SECTION.value
            )
            metadata["is_section_heading"] = True
            metadata.setdefault("heading_level", 1 if label == "title" else 2)
        elif label == "table":
            table_payload = _docling_table_payload(item)
            if not table_payload:
                continue
            table_index = table_index_by_page.get(page_value, 0) + 1
            table_index_by_page[page_value] = table_index
            content = _render_table_markdown(table_payload["cells"], header_rows=table_payload["header_rows"])
            metadata.update(table_payload)
            metadata.update(
                {
                    "kind": BlockType.TABLE.value,
                    "semantic_role": SemanticRole.TABLE.value,
                    "table_index": table_index,
                }
            )
            block_type = BlockType.TABLE
        elif label == "picture":
            caption = ""
            caption_text = getattr(item, "caption_text", None)
            if callable(caption_text):
                try:
                    caption = str(caption_text() or "").strip()
                except Exception:
                    caption = ""
            content = caption or text or "figure"
            metadata.update(
                {
                    "kind": BlockType.IMAGE.value,
                    "semantic_role": SemanticRole.IMAGE.value,
                    "figure_index": position,
                    "figure_kind": "image",
                }
            )
            if caption:
                metadata["alt_text"] = caption
            block_type = BlockType.IMAGE
        elif label in {"page_header", "page_footer"}:
            metadata["semantic_role"] = SemanticRole.HEADER_FOOTER.value
            metadata["kind"] = "header_footer"
        elif label in {"formula", "code"} and text:
            metadata["semantic_role"] = SemanticRole.PARAGRAPH.value
            # A transcribed formula is kept as-is and marked unverified: correct
            # LaTeX syntax is not evidence that the content matches the source.
            metadata["formula_unverified"] = True
        if not content:
            continue
        if block_type is None:
            block_type = BlockType.PARAGRAPH
            metadata.setdefault("kind", "paragraph")
            metadata.setdefault("semantic_role", SemanticRole.PARAGRAPH.value)

        formatting = getattr(item, "formatting", None)
        hyperlink = getattr(item, "hyperlink", None)
        runs: list[dict[str, Any]] = []
        if formatting is not None:
            run: dict[str, Any] = {"text": content}
            if bool(getattr(formatting, "bold", False)):
                run["bold"] = True
            if bool(getattr(formatting, "italic", False)):
                run["italic"] = True
            if bool(getattr(formatting, "underline", False)):
                run["underline"] = True
            script = getattr(getattr(formatting, "script", None), "value", None)
            if str(script or "") in {"superscript", "subscript"}:
                run["vertical_align"] = str(script)
            if len(run) > 1:
                runs.append(run)
        if hyperlink:
            runs.append({"text": content, "link": str(hyperlink)})
        if runs:
            metadata["runs"] = runs

        blocks.append(
            Block(
                block_id=f"{request.doc_id}-{provider_name}-{position}",
                doc_id=request.doc_id,
                type=block_type,
                content=content,
                metadata=metadata,
            )
        )
        position += 1
    return blocks if len(blocks) > 1 else None


def _docling_document_markdown(document: Any) -> str:
    if document is None:
        return ""
    if isinstance(document, Mapping):
        direct = document.get("markdown") or document.get("text") or document.get("content")
        if direct:
            return str(direct).strip()
        exporter = document.get("export_to_markdown")
        if callable(exporter):
            return str(exporter()).strip()
        return str(document.get("document") or "").strip()
    exporter = getattr(document, "export_to_markdown", None)
    if callable(exporter):
        return str(exporter()).strip()
    for attr in ("markdown", "text", "content"):
        value = getattr(document, attr, None)
        if value:
            return str(value).strip()
    return str(document or "").strip()


def _normalize_pymupdf4llm_pages(markdown_result: Any) -> list[tuple[int, str]]:
    if isinstance(markdown_result, str):
        pages = [
            (index, text.strip())
            for index, text in enumerate(markdown_result.split("\f"), start=1)
            if text.strip()
        ]
        return pages or [(1, markdown_result.strip())]
    if isinstance(markdown_result, Sequence) and not isinstance(markdown_result, (bytes, bytearray)):
        pages: list[tuple[int, str]] = []
        for fallback_page, item in enumerate(markdown_result, start=1):
            if isinstance(item, Mapping):
                metadata = item.get("metadata")
                page_value = item.get("page") or item.get("page_number")
                if page_value is None and isinstance(metadata, Mapping):
                    page_value = metadata.get("page") or metadata.get("page_number")
                page_number = _coerce_page_number(page_value, default=fallback_page)
                text = str(item.get("text") or item.get("markdown") or "").strip()
            else:
                page_number = fallback_page
                text = str(item or "").strip()
            if text:
                pages.append((page_number, text))
        return pages or [(1, "")]
    return [(1, str(markdown_result or "").strip())]


def _coerce_page_number(value: Any, *, default: int) -> int:
    try:
        page_number = int(value)
    except (TypeError, ValueError):
        return default
    return page_number if page_number >= 1 else page_number + 1


def _markdown_segments(markdown: str, *, detect_tables: bool) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []
    current: list[str] = []
    current_table: list[str] = []

    def flush_paragraph() -> None:
        nonlocal current
        text = "\n".join(line for line in current if line.strip()).strip()
        current = []
        if text:
            segments.append({"type": BlockType.PARAGRAPH, "text": text})

    def flush_table() -> None:
        nonlocal current_table
        text = "\n".join(line for line in current_table if line.strip()).strip()
        current_table = []
        if text:
            segments.append({"type": BlockType.TABLE, "text": text})

    for raw_line in str(markdown or "").splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped:
            flush_table()
            flush_paragraph()
            continue
        heading = re.match(r"^(#{1,6})\s+(.+?)\s*$", stripped)
        if heading:
            flush_table()
            flush_paragraph()
            segments.append(
                {
                    "type": BlockType.TITLE,
                    "text": heading.group(2).strip(),
                    "heading_level": len(heading.group(1)),
                }
            )
            continue
        if detect_tables and _looks_markdown_table_line(stripped):
            flush_paragraph()
            current_table.append(stripped)
            continue
        flush_table()
        current.append(stripped)
    flush_table()
    flush_paragraph()
    return segments


def _looks_markdown_table_line(line: str) -> bool:
    if "|" not in line:
        return False
    cells = [cell.strip() for cell in line.strip("|").split("|")]
    return len(cells) >= 2 and any(cell for cell in cells)


def _markdown_table_cells(markdown: str) -> list[list[str]]:
    rows: list[list[str]] = []
    for raw_line in str(markdown or "").splitlines():
        line = raw_line.strip()
        if not _looks_markdown_table_line(line):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if cells and all(re.fullmatch(r":?-{3,}:?", cell or "") for cell in cells):
            continue
        rows.append(cells)
    return rows


# --- A5: image OCR parser (RapidOCR + onnxruntime) ----------------------------


class ImageOcrParser(ParserAdapter):
    """Image parser backed by RapidOCR (CPU-friendly, no GPU dependency).

    Each detected text region becomes one PARAGRAPH block whose metadata
    carries the polygon ``bbox``, recogniser ``confidence`` and reading order.
    The first emitted block is a TITLE block derived from the file stem so
    downstream chunkers and indexers behave consistently with the other
    parsers in this module.
    """

    name = "image-ocr"

    def __init__(
        self,
        *,
        media_types: Sequence[str],
        extensions: Sequence[str],
        options: Mapping[str, Any] | None = None,
        ocr_provider_settings: OcrProviderSettings | None = None,
    ) -> None:
        self._media_types = {item.lower() for item in media_types}
        self._extensions = {item.lower() for item in extensions}
        opts = dict(options or {})
        self._confidence_threshold = float(opts.get("confidence_threshold", 0.5))
        self._merge_short_enabled = bool(opts.get("merge_short_blocks", False))
        self._short_block_min_length = int(opts.get("short_block_min_length", 3))
        self._ocr_provider_settings = (
            ocr_provider_settings or _DEFAULT_OCR_PROVIDER_SETTINGS
        )
        # Cached singleton; RapidOCR initialisation loads ~50MB of ONNX models.
        self._engine: Any = None

    def supports(self, *, media_type: str | None, suffix: str) -> bool:
        normalized_type = (media_type or "").lower()
        normalized_suffix = suffix.lower()
        return normalized_type in self._media_types or normalized_suffix in self._extensions

    def _ensure_engine(self) -> Any:
        if self._engine is None:
            self._engine = build_ocr_engine(self._ocr_provider_settings)
        return self._engine

    def parse(self, request: ParseRequest) -> Sequence[Block]:
        engine = self._ensure_engine()
        document_path = Path(request.file_path)
        result, _elapse = engine(str(document_path))
        regions: list[tuple[list[list[float]], str, float]] = list(result or [])

        blocks: list[Block] = [
            Block(
                block_id=f"{request.doc_id}-title",
                doc_id=request.doc_id,
                type=BlockType.TITLE,
                content=source_title(request),
                metadata=_provider_metadata({
                    "page": 1,
                    "semantic_role": SemanticRole.TITLE.value,
                }, parser_name=self.name),
            )
        ]

        kept: list[tuple[list[list[float]], str, float]] = []
        for entry in regions:
            try:
                box, text, confidence = entry
            except (TypeError, ValueError):
                continue
            if not isinstance(text, str) or not text.strip():
                continue
            try:
                confidence_value = float(confidence)
            except (TypeError, ValueError):
                confidence_value = 0.0
            if confidence_value < self._confidence_threshold:
                continue
            kept.append((box, text.strip(), confidence_value))

        # Reading order: top-to-bottom, then left-to-right.
        def _order_key(item: tuple[list[list[float]], str, float]) -> tuple[float, float]:
            box = item[0]
            ys = [float(point[1]) for point in box]
            xs = [float(point[0]) for point in box]
            return (min(ys), min(xs))

        kept.sort(key=_order_key)

        position = 1
        for box, text, confidence_value in kept:
            xs = [float(point[0]) for point in box]
            ys = [float(point[1]) for point in box]
            bbox = (min(xs), min(ys), max(xs), max(ys))
            blocks.append(
                Block(
                    block_id=f"{request.doc_id}-p-{position}",
                    doc_id=request.doc_id,
                    type=BlockType.PARAGRAPH,
                    content=text,
                    metadata=_provider_metadata({
                        "page": 1,
                        "position": position,
                        "bbox": bbox,
                        "confidence": confidence_value,
                        "ocr_engine": "rapidocr_onnxruntime",
                        "semantic_role": SemanticRole.PARAGRAPH.value,
                    }, parser_name=self.name),
                )
            )
            position += 1

        if len(blocks) == 1:
            raise RuntimeError("OCR returned no text above the configured confidence threshold")
        return tuple(blocks)


# --- A3 dual-channel: pdfplumber-backed layout extraction ---------------------


@dataclass(slots=True)
class _PdfTable:
    bbox: tuple[float, float, float, float]
    cells: list[list[str]]
    ocr_lines: list[dict[str, Any]] = _dc_field(default_factory=list)
    scan_grid: bool = False
    unresolved_cells: list[dict[str, Any]] = _dc_field(default_factory=list)
    visual_blanks: list[dict[str, Any]] = _dc_field(default_factory=list)
    native_notes: list[dict[str, Any]] = _dc_field(default_factory=list)

    @property
    def row_count(self) -> int:
        return len(self.cells)

    @property
    def col_count(self) -> int:
        return max((len(row) for row in self.cells), default=0)

    def render_text(self) -> str:
        """Render cells as a tab-separated table for human-readable storage.

        Cells are joined per row with TAB; rows joined by newline. Empty cells
        become an empty string. The structured form is preserved in metadata so
        downstream consumers can re-parse it without relying on this rendering.
        """

        lines: list[str] = []
        for row in self.cells:
            cleaned = ["" if cell is None else str(cell).strip().replace("\t", " ") for cell in row]
            lines.append("\t".join(cleaned))
        return "\n".join(lines)


@dataclass(slots=True, frozen=True)
class _FigureDescription:
    text: str
    caption_confidence: float
    figure_kind: str


@dataclass(slots=True, frozen=True)
class _FigureRegion:
    bbox: tuple[float, float, float, float]
    description: str
    source_kind: str = "pdf-image"
    object_name: str | None = None
    caption_confidence: float = 0.15
    figure_kind: str = "generic"


@dataclass(slots=True, frozen=True)
class _PdfTextLine:
    text: str
    x0: float
    top: float
    x1: float
    bottom: float


@dataclass(slots=True)
class _PageLayout:
    page_number: int
    width: float
    height: float
    #: Page rotation as the PDF declares it; coordinates are relative to the page
    #: box after rotation, so a consumer cropping an image needs this to match.
    rotation: int = 0
    text_without_tables: str | None = None
    tables: list[_PdfTable] = _dc_field(default_factory=list)
    figure_regions: list[_FigureRegion] = _dc_field(default_factory=list)
    figure_text_breaks: dict[tuple[float, float, float, float], int] = _dc_field(default_factory=dict)
    table_breaks: tuple[int, ...] = ()
    native_body_clip: dict[str, Any] | None = None
    column_count_hint: int = 1
    layout_reading_order_applied: bool = False
    layout_reading_order_strategy: str | None = None
    layout_reading_order_confidence: float | None = None
    layout_elapsed_s: float = 0.0
    ocr_attempt_reason: str | None = None
    ocr_fallback_reason: str | None = None
    ocr_acceptance_reason: str | None = None
    ocr_rejection_reason: str | None = None
    ocr_error_reason: str | None = None
    ocr_region_failures: list[dict[str, Any]] = _dc_field(default_factory=list)
    ocr_region_evidence: list[dict[str, Any]] = _dc_field(default_factory=list)
    unassigned_ocr_reviews: list[dict[str, Any]] = _dc_field(default_factory=list)
    native_script_verified: bool = False
    ocr_lines: list[dict[str, Any]] = _dc_field(default_factory=list)
    native_symbol_glyph_mappings: list[dict[str, Any]] = _dc_field(default_factory=list)
    native_text_token_count: int = 0
    final_text_token_count: int = 0
    ocr_engine_init_elapsed_s: float = 0.0
    ocr_render_elapsed_s: float = 0.0
    ocr_input_prepare_elapsed_s: float = 0.0
    ocr_engine_exec_elapsed_s: float = 0.0
    ocr_call_elapsed_s: float = 0.0
    ocr_provider_elapsed_s: float = 0.0
    ocr_provider_det_elapsed_s: float = 0.0
    ocr_provider_cls_elapsed_s: float = 0.0
    ocr_provider_rec_elapsed_s: float = 0.0
    ocr_provider_crop_count: int = 0
    ocr_provider_cls_rotate_positive_count: int = 0
    ocr_provider_cls_rotate_high_count: int = 0
    ocr_postprocess_elapsed_s: float = 0.0
    ocr_total_elapsed_s: float = 0.0


@dataclass(slots=True)
class _OcrStageTimings:
    engine_init_elapsed_s: float = 0.0
    render_elapsed_s: float = 0.0
    input_prepare_elapsed_s: float = 0.0
    engine_exec_elapsed_s: float = 0.0
    call_elapsed_s: float = 0.0
    provider_elapsed_s: float = 0.0
    provider_det_elapsed_s: float = 0.0
    provider_cls_elapsed_s: float = 0.0
    provider_rec_elapsed_s: float = 0.0
    provider_crop_count: int = 0
    provider_cls_rotate_positive_count: int = 0
    provider_cls_rotate_high_count: int = 0
    postprocess_elapsed_s: float = 0.0
    total_elapsed_s: float = 0.0
    ocr_lines: list[dict[str, Any]] = _dc_field(default_factory=list)
    #: Regions that were actually enhanced on a mixed page (0 = whole-page/there
    #: was nothing to enhance).  The caller uses this to keep a merged page's text
    #: out of the page OCR cache.
    regions_enhanced: int = 0
    cell_original_reading: str | None = None
    verified_native_lines: list[_PageTextLine] | None = None
    ocr_region_failures: list[dict[str, Any]] = _dc_field(default_factory=list)
    ocr_region_evidence: list[dict[str, Any]] = _dc_field(default_factory=list)


def _coerce_page_rotation(value: Any) -> int:
    try:
        rotation = int(value or 0) % 360
    except (TypeError, ValueError):
        return 0
    return rotation if rotation in {0, 90, 180, 270} else 0


def _pdf_source_region(
    *,
    kind: str,
    page_number: int,
    bbox: Sequence[float] | None,
    page_layout: Any,
) -> dict[str, Any] | None:
    """Where a region came from, in coordinates a consumer can crop with.

    A page number alone does not let a reader show the original table or figure
    image: the region has to say which box, in which units, with which origin and
    page rotation, and how big the page was, so the box can be turned into the
    fractions an image renderer needs.  Tables and figures share this contract, so
    one helper serves both.
    """

    if not bbox or len(bbox) < 4:
        return None
    try:
        x0, top, x1, bottom = (float(value) for value in bbox[:4])
    except (TypeError, ValueError):
        return None
    width = float(getattr(page_layout, "width", 0.0) or 0.0)
    height = float(getattr(page_layout, "height", 0.0) or 0.0)
    region: dict[str, Any] = {
        "kind": kind,
        "page_number": int(page_number),
        "bbox": (x0, top, x1, bottom),
        "unit": "pt",
        "origin": "top_left",
        "rotation_degrees": _coerce_page_rotation(getattr(page_layout, "rotation", 0)),
        "page_width": width,
        "page_height": height,
    }
    if width > 0.0 and height > 0.0:
        # Fractional box, so a renderer does not have to know the page size twice.
        region["crop_fraction"] = (
            round(x0 / width, 6),
            round(top / height, 6),
            round(x1 / width, 6),
            round(bottom / height, 6),
        )
    return region


@dataclass(slots=True)
class _OcrLine:
    bbox: tuple[float, float, float, float]
    text: str
    confidence: float
    column_index: int = 0


_PDF_FIGURE_KEYWORD_PATTERN = re.compile(
    r"(?:流程图|流程|示意图|结构图|架构图|关系图|原理图|布置图|组织机构图|图示|图片|照片|Figure|Fig\.?|Illustration|Image|Photo|Chart|Diagram|Flow\s*Chart|Flowchart|Workflow|Process\s+Map|Architecture\s+Diagram)",
    re.IGNORECASE,
)

_GENERIC_PDF_FIGURE_DESCRIPTION_PATTERN = re.compile(r"^第\s*\d+\s*页图示区域$")


def _estimate_token_count(text: str | None) -> int:
    return len(_OCR_TOKEN_RE.findall(str(text or "")))


def _select_pdf_layout_work(
    page_texts: Sequence[str],
    pages: Sequence[Any],
    *,
    min_cid_tokens: int,
    min_cid_char_ratio: float,
    max_page_ratio: float,
    min_pages: int,
) -> tuple[set[int], set[int], set[int]] | None:
    """Select layout pages and the expensive work required on each page.

    ``None`` means that the document is too small or too layout-heavy for a
    selective pass, so callers should retain the historical full-document
    behaviour.  The tuple contains ``(layout_pages, table_pages,
    figure_pages)``.  An empty first set is a deliberate fast path: no page
    has evidence of tables, figures, columns, or OCR-worthy text.

    The detector intentionally uses only the native text already extracted by
    pypdf plus cheap image resource hints. It is conservative around common
    aviation/manual markers (tables, part numbers, FIG-ITEM) and retains all
    pages with OCR/empty-text signals.  Product profiles that require strict
    fidelity bypass this helper before it is called.
    """

    total_pages = len(page_texts)
    if total_pages < max(1, int(min_pages)):
        return None

    selected: set[int] = set()
    table_pages: set[int] = set()
    figure_pages: set[int] = set()
    for page_number, text in enumerate(page_texts, start=1):
        raw_text = str(text or "")
        stripped = raw_text.strip()
        lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
        image_count = 0
        has_large_image = False
        if page_number - 1 < len(pages):
            page = pages[page_number - 1]
            try:
                image_count, has_large_image = _pdf_page_image_hints(page)
            except Exception:
                image_count = 0

        ocr_reason = _ocr_fallback_reason_for_page(
            raw_text,
            min_cid_tokens=min_cid_tokens,
            min_cid_char_ratio=min_cid_char_ratio,
        )
        column_like_lines = sum(
            1
            for line in lines
            if len(_PDF_LAYOUT_COLUMN_SPLIT_PATTERN.split(line)) >= 2
        )
        table_like_lines = sum(1 for line in lines if len(_PDF_LAYOUT_COLUMN_SPLIT_PATTERN.split(line)) >= 3)
        normalized_lines = [line.casefold() for line in lines]
        has_units_per_assy_header = any(
            line in {"units per assy", "units per assembly"}
            or (
                line == "units"
                and index + 2 < len(normalized_lines)
                and normalized_lines[index + 1] == "per"
                and normalized_lines[index + 2] in {"assy", "assembly"}
            )
            for index, line in enumerate(normalized_lines)
        )
        has_layout_marker = _PDF_LAYOUT_HINT_PATTERN.search(raw_text) is not None
        has_strong_table_marker = (
            _PDF_STRONG_TABLE_LAYOUT_HINT_PATTERN.search(raw_text) is not None
            or _PDF_PROCEDURE_TABLE_LINE_PATTERN.search(raw_text) is not None
            or has_units_per_assy_header
            or (
                column_like_lines >= 2
                and _PDF_PART_NUMBER_TABLE_HEADER_PATTERN.search(raw_text) is not None
            )
        )
        has_figure_marker = _PDF_FIGURE_LAYOUT_HINT_PATTERN.search(raw_text) is not None
        # Some CJK PDFs emit each draw operation as a short line, without any
        # textual column-gap marker. Their coordinates need the layout pass.
        fragmented_native = (
            len(lines) >= 40
            and sum(len(line) <= 12 for line in lines) >= len(lines) * 0.5
            and len(re.findall(r"[\u4e00-\u9fff]", raw_text)) >= 80
        )

        # Empty pages with an embedded image can be scanned/image-only pages,
        # so they stay on the layout route.  Truly empty pages without an
        # image do not need OCR/layout work and should remain on the fast path.
        if (
            (not stripped and image_count > 0)
            or (ocr_reason is not None and ocr_reason != "empty_text")
            or has_layout_marker
            or image_count >= 5
            or has_large_image
            or column_like_lines >= 2
            or fragmented_native
        ):
            selected.add(page_number)
        # Generic words such as ``Table 602`` occur throughout narrative
        # prose and caused expensive table detection on 169 pages in the
        # representative manual.  Keep those pages on the layout/text route,
        # but invoke ``find_tables`` only for stronger table markers or clear
        # multi-column evidence.  The latter remains conservative for ruled
        # tables whose native text has weak marker vocabulary.
        if has_strong_table_marker or table_like_lines >= 4:
            table_pages.add(page_number)
        if has_figure_marker or has_large_image or image_count >= 5 or (not stripped and image_count > 0):
            figure_pages.add(page_number)

    ratio = len(selected) / total_pages
    bounded_max_ratio = max(0.0, min(1.0, float(max_page_ratio)))
    if ratio > bounded_max_ratio:
        return None
    return selected, table_pages & selected, figure_pages & selected


def _pdf_page_image_hints(page: Any) -> tuple[int, bool]:
    """Read image count and bitmap size hints without decoding image bytes.

    ``pypdf.PageObject.images`` resolves and decodes every image, which is
    unnecessary for direct XObjects. The size hint brings a lone substantial
    bitmap onto the layout route; validation of its displayed size and position
    still belongs to the figure extractor.
    """

    has_large_image = False
    try:
        resources = page.get("/Resources")
        if resources is None:
            return len(getattr(page, "images", ()) or ()), False
        if hasattr(resources, "get_object"):
            resources = resources.get_object()
        xobjects = resources.get("/XObject") if hasattr(resources, "get") else None
        if xobjects is None:
            return len(getattr(page, "images", ()) or ()), False
        if hasattr(xobjects, "get_object"):
            xobjects = xobjects.get_object()
        count = 0
        has_form = False
        for reference in xobjects.values():
            try:
                image_object = reference.get_object() if hasattr(reference, "get_object") else reference
                subtype = str(image_object.get("/Subtype") or "")
            except Exception:
                return len(getattr(page, "images", ()) or ()), has_large_image
            if subtype == "/Image":
                count += 1
                if not has_large_image:
                    width = _coerce_float(image_object.get("/Width")) or 0
                    height = _coerce_float(image_object.get("/Height")) or 0
                    has_large_image = min(width, height) >= 128
            elif subtype == "/Form":
                has_form = True
        if has_form:
            return len(getattr(page, "images", ()) or ()), has_large_image
        return count, has_large_image
    except Exception:
        return len(getattr(page, "images", ()) or ()), has_large_image


def _select_pdf_layout_pages(
    page_texts: Sequence[str],
    pages: Sequence[Any],
    *,
    min_cid_tokens: int,
    min_cid_char_ratio: float,
    max_page_ratio: float,
    min_pages: int,
) -> set[int] | None:
    """Backward-compatible view of :func:`_select_pdf_layout_work`."""

    work = _select_pdf_layout_work(
        page_texts,
        pages,
        min_cid_tokens=min_cid_tokens,
        min_cid_char_ratio=min_cid_char_ratio,
        max_page_ratio=max_page_ratio,
        min_pages=min_pages,
    )
    return None if work is None else work[0]


def _pdf_char_reading_frame(
    chars: Sequence[Mapping[str, Any]],
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    """The reading direction of a run of characters, or ``None`` when upright.

    A wide catalogue table often rotates its column headers 90° so they fit in a
    narrow column.  The page's own text is upright, so nothing flags the cell as
    unusual, and a left-to-right line reader returns those characters in the
    wrong order: ``SCREW OF THE COVER`` comes back as ``REVOC EHT FO WERCS``.

    The direction is read from the character matrices rather than guessed from the
    page rotation: pdfminer's ``(a, b, c, d, e, f)`` maps text space to user
    space (y up), so the advance direction is ``(a, -b)`` and the direction of the
    next line is ``(-c, d)`` once both are expressed in pdfplumber's y-down space.
    """

    upright = 0
    frames: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for char in chars:
        matrix = char.get("matrix")
        if not matrix or len(matrix) < 4:
            continue
        try:
            a, b, c, d = (float(matrix[0]), float(matrix[1]), float(matrix[2]), float(matrix[3]))
        except (TypeError, ValueError):
            continue
        advance = (a, -b)
        down = (-c, d)
        advance_length = math.hypot(*advance)
        if advance_length <= 0.0:
            continue
        advance = (advance[0] / advance_length, advance[1] / advance_length)
        down_length = math.hypot(*down)
        down = (
            (down[0] / down_length, down[1] / down_length) if down_length > 0.0 else (0.0, 1.0)
        )
        if (
            abs(advance[0] - 1.0) <= 0.01
            and abs(advance[1]) <= 0.01
            and abs(down[0]) <= 0.01
            and abs(down[1] - 1.0) <= 0.01
        ):
            upright += 1
            continue
        frames.append((advance, down))
    if not frames or upright >= len(frames):
        return None
    advance_x = sum(frame[0][0] for frame in frames) / len(frames)
    advance_y = sum(frame[0][1] for frame in frames) / len(frames)
    down_x = sum(frame[1][0] for frame in frames) / len(frames)
    down_y = sum(frame[1][1] for frame in frames) / len(frames)
    advance_length = math.hypot(advance_x, advance_y)
    down_length = math.hypot(down_x, down_y)
    if advance_length <= 0.0 or down_length <= 0.0:
        return None
    return (
        (advance_x / advance_length, advance_y / advance_length),
        (down_x / down_length, down_y / down_length),
    )


def _text_along_char_direction(chars: Sequence[Mapping[str, Any]]) -> str | None:
    """Read characters along their own direction, or ``None`` if they are upright."""

    frame = _pdf_char_reading_frame(chars)
    if frame is None:
        return None
    (advance_x, advance_y), (down_x, down_y) = frame
    placed: list[tuple[float, float, float, Mapping[str, Any]]] = []
    sizes: list[float] = []
    for char in chars:
        text = str(char.get("text") or "")
        if not text:
            continue
        try:
            x0 = float(char["x0"])
            x1 = float(char["x1"])
            top = float(char["top"])
            bottom = float(char["bottom"])
        except (KeyError, TypeError, ValueError):
            continue
        center_x = (x0 + x1) / 2.0
        center_top = (top + bottom) / 2.0
        along = center_x * advance_x + center_top * advance_y
        down = center_x * down_x + center_top * down_y
        # The glyph's own extent along the reading direction, so adjacent
        # characters are not mistaken for separate words.
        half_extent = (
            abs(advance_x) * (x1 - x0) + abs(advance_y) * (bottom - top)
        ) / 2.0
        placed.append((down, along, half_extent, char))
        try:
            sizes.append(float(char["size"]))
        except (KeyError, TypeError, ValueError):
            continue
    if not placed:
        return None
    size = sorted(sizes)[len(sizes) // 2] if sizes else 8.0
    line_tolerance = max(1.5, size * 0.5)
    space_gap = max(1.0, size * 0.3)
    placed.sort(key=lambda item: (item[0], item[1]))
    lines: list[list[tuple[float, float, Mapping[str, Any]]]] = []
    current: list[tuple[float, float, Mapping[str, Any]]] = []
    current_down: float | None = None
    for down, along, half_extent, char in placed:
        if current_down is None or abs(down - current_down) <= line_tolerance:
            current.append((along, half_extent, char))
            current_down = down if current_down is None else (current_down + down) / 2.0
            continue
        lines.append(current)
        current = [(along, half_extent, char)]
        current_down = down
    if current:
        lines.append(current)

    rendered: list[str] = []
    for line in lines:
        line.sort(key=lambda item: item[0])
        parts: list[str] = []
        previous_end: float | None = None
        for along, half_extent, char in line:
            if previous_end is not None and along - half_extent - previous_end > space_gap:
                parts.append(" ")
            parts.append(str(char.get("text") or ""))
            previous_end = along + half_extent
        rendered.append("".join(parts).strip())
    text = "\n".join(part for part in rendered if part)
    return text or None


def _chars_in_bbox(
    chars: Sequence[Mapping[str, Any]], bbox: Sequence[float] | None
) -> list[Mapping[str, Any]]:
    """Characters whose centre lies inside a box (pdfplumber's own rule)."""

    if not bbox or len(bbox) < 4:
        return []
    x0, top, x1, bottom = (float(value) for value in bbox[:4])
    kept: list[Mapping[str, Any]] = []
    for char in chars:
        try:
            horizontal = (float(char["x0"]) + float(char["x1"])) / 2.0
            vertical = (float(char["top"]) + float(char["bottom"])) / 2.0
        except (KeyError, TypeError, ValueError):
            continue
        if x0 <= horizontal < x1 and top <= vertical < bottom:
            kept.append(char)
    return kept


def _page_has_rotated_text(chars: Sequence[Mapping[str, Any]]) -> bool:
    """Whether any character on the page advances in another direction than +x.

    One cheap pass decides if the cell-by-cell direction work is needed at all, so
    a page of ordinary upright text costs nothing for it.
    """

    for char in chars:
        matrix = char.get("matrix")
        if not matrix or len(matrix) < 4:
            continue
        try:
            a, b = float(matrix[0]), float(matrix[1])
        except (TypeError, ValueError):
            continue
        length = math.hypot(a, b)
        if length > 0.0 and (
            abs(a / length - 1.0) > 0.01 or abs(b / length) > 0.01
        ):
            return True
    return False


def _garbled_table_cell(text: str) -> bool:
    if not text.strip():
        return False
    if "\ufffd" in text or any(unicodedata.category(c) == "Co" for c in text):
        return True
    # A single CID can be the entire value. Repeated numbers are valid in grids.
    return detect_page_garble_reason(
        text, min_cid_tokens=1, min_cid_char_ratio=0.0
    ) in {"cid_dense", "control_char_dense", "pdf_name_dense", "low_printable_ratio"}


def _pdf_table_cells(
    page: Any,
    table: Any,
    *,
    rotated_text: bool,
    page_number: int | None = None,
) -> list[list[str]]:
    """Read a pdfplumber table and correct known extraction cases.

    ``Table.extract()`` reads every cell left to right.  A wide catalogue table
    rotates its column headers 90° so they fit, and those cells then come back
    reversed ("REVOC EHT FO WERCS" for "SCREW OF THE COVER").  The base extraction
    is kept as it is -- it costs one pass per row -- and each cell is re-read only
    when its own characters run in another direction.  On upright pages, recover
    rows when an IPL table has been extracted as a single tall body row.
    """

    cells = table.extract() or []
    chars = getattr(page, "chars", None) or []
    if rotated_text and chars:
        rows = getattr(table, "rows", ()) or ()
        for row_index, row in enumerate(rows):
            if row_index >= len(cells):
                break
            row_chars = _chars_in_bbox(chars, getattr(row, "bbox", None))
            if not row_chars:
                continue
            for col_index, cell_bbox in enumerate(getattr(row, "cells", ()) or ()):
                if col_index >= len(cells[row_index]):
                    break
                text = _text_along_char_direction(_chars_in_bbox(row_chars, cell_bbox))
                if text is not None:
                    cells[row_index][col_index] = text
    if rotated_text:
        return cells
    try:
        return _recover_pdf_ipl_table_rows(page, table, cells) or cells
    except PdfIplRowExtractionError as exc:
        cause = exc.__cause__ or exc
        _LOGGER.warning(
            "Retaining the extracted PDF IPL table after row recovery failed "
            "page=%s bbox=%s exception=%s: %s",
            page_number,
            getattr(table, "bbox", None),
            type(cause).__name__,
            cause,
            exc_info=True,
        )
        return cells



def _extract_pdfplumber_layout(
    file_path: str,
    *,
    min_rows: int,
    min_cols: int,
    layout_reading_order_enabled: bool,
    ocr_page_text_fn: Callable[
        [Any, Sequence[tuple[float, float, float, float]], int, str | None],
        tuple[str | None, str | None, str | None, _OcrStageTimings],
    ] | None = None,
    review_body_fn: Callable[..., str] | None = None,
    preserve_native_fn: Callable[..., bool] | None = None,
    ocr_table_fn: Callable[[Any, _PdfTable, list[Any], int, int, Any], None] | None = None,
    ocr_cache: "PageOcrCache | None" = None,
    ocr_cache_fast_path: bool = True,
    ocr_cache_identity: tuple[str, str] | None = None,
    page_numbers: set[int] | None = None,
    table_page_numbers: set[int] | None = None,
    figure_page_numbers: set[int] | None = None,
    word_page_numbers: set[int] | None = None,
) -> list[_PageLayout]:
    """Extract per-page layout (tables + table-stripped text) using pdfplumber.

    Returns an empty list when pdfplumber is unavailable; callers should treat
    that as "dual channel disabled for this run" and fall through to pypdf
    behaviour without raising.

    ``ocr_cache_identity`` is ``(provider_tag, options_repr)`` from
    :func:`~parsecore.ocr_cache.ocr_cache_identity`.  It is required whenever
    ``ocr_cache`` is enabled: caching one engine's output under a fixed key would
    keep serving it after the OCR provider or its options changed.
    """

    if ocr_cache is not None and ocr_cache.enabled and ocr_cache_identity is None:
        raise ValueError(
            "ocr_cache_identity is required when ocr_cache is enabled; "
            "call ocr_cache_identity(settings) from the caller"
        )
    cache_provider_tag, cache_options_repr = ocr_cache_identity or ("unknown", "")

    try:
        import pdfplumber  # type: ignore
    except ImportError:
        return []

    layouts: list[_PageLayout] = []
    with pdfplumber.open(file_path) as document, native_review_document(file_path) as native_review:
        for index, page in enumerate(document.pages, start=1):
            if page_numbers is not None and index not in page_numbers:
                # Keep positional alignment with pypdf while avoiding the
                # expensive table/figure/column work on native-text pages.
                try:
                    native_text = page.extract_text() or ""
                except Exception:
                    native_text = None
                native_symbol_mappings: list[dict[str, Any]] = []
                if native_text is not None:
                    native_text, native_symbol_mappings = _normalize_pdf_symbol_text(
                        page, native_text
                    )
                layouts.append(
                    _PageLayout(
                        page_number=index,
                        width=float(page.width or 0.0),
                        height=float(page.height or 0.0),
                        text_without_tables=native_text,
                        native_symbol_glyph_mappings=native_symbol_mappings,
                    )
                )
                continue
            # On an adaptive run, OCR-only pages can reuse their cached text
            # without paying for table detection, figure inspection, or a
            # second native-text extraction.  Pages that may contain tables
            # or figures still take the full layout path so the cache cannot
            # hide structured content.
            if (
                ocr_page_text_fn is not None
                and ocr_cache is not None
                and ocr_cache.enabled
                and ocr_cache_fast_path
                and table_page_numbers is not None
                and figure_page_numbers is not None
                and index not in table_page_numbers
                and index not in figure_page_numbers
            ):
                cached_ocr_entry = ocr_cache.get_entry(
                    file_path=file_path,
                    page_number=index,
                    provider_tag=cache_provider_tag,
                    options_repr=cache_options_repr,
                )
                cached_ocr_text = (
                    cached_ocr_entry.get("text")
                    if cached_ocr_entry is not None
                    else None
                )
                cached_ocr_lines = (
                    cached_ocr_entry.get("lines")
                    if cached_ocr_entry is not None
                    else None
                )
                if isinstance(cached_ocr_text, str) and isinstance(cached_ocr_lines, list) and cached_ocr_lines:
                    cached_ocr_text, native_symbol_mappings = _normalize_pdf_symbol_text(
                        page, cached_ocr_text
                    )
                    cached_ocr_lines, line_symbol_mappings = _normalize_pdf_symbol_line_records(
                        page, cached_ocr_lines
                    )
                    native_symbol_mappings = _merge_symbol_mapping_evidence(
                        native_symbol_mappings,
                        line_symbol_mappings,
                    )
                    token_count = _estimate_token_count(cached_ocr_text)
                    layouts.append(
                        _PageLayout(
                            page_number=index,
                            width=float(page.width or 0.0),
                            height=float(page.height or 0.0),
                            text_without_tables=cached_ocr_text,
                            column_count_hint=1,
                            layout_reading_order_confidence=0.98,
                            ocr_attempt_reason="cid_dense",
                            ocr_fallback_reason="cid_dense",
                            ocr_acceptance_reason="cache_hit",
                            native_text_token_count=token_count,
                            final_text_token_count=token_count,
                            ocr_lines=[
                                dict(line)
                                for line in cached_ocr_lines
                                if isinstance(line, Mapping)
                            ],
                            native_symbol_glyph_mappings=native_symbol_mappings,
                        )
                    )
                    continue
            page_started = time.monotonic()
            tables: list[_PdfTable] = []
            table_bboxes: list[tuple[float, float, float, float]] = []
            page_has_rotated_text = _page_has_rotated_text(getattr(page, "chars", None) or [])
            recovered_prose = []
            if table_page_numbers is None or index in table_page_numbers:
                try:
                    found = page.find_tables() or []
                except Exception:  # pragma: no cover - pdfplumber edge cases
                    found = []
                for table in found:
                    try:
                        cells = _pdf_table_cells(
                            page,
                            table,
                            rotated_text=page_has_rotated_text,
                            page_number=index,
                        )
                    except Exception:
                        cells = []
                    native_rows = getattr(table, "rows", ()) or ()
                    # Structural row recovery can change the number of rows.
                    # Never pair those reconstructed values with unrelated boxes.
                    boxes = [getattr(row, "cells", ()) for row in native_rows]
                    aligned = len(boxes) == len(cells) and all(
                        len(row) == len(box) for row, box in zip(cells, boxes)
                    )
                    if (aligned and not page_has_rotated_text and is_indented_prose(page, boxes, cells)
                            and not any(_garbled_table_cell(c or "") for row in cells for c in row)):
                        recovered_prose.extend(
                            (box, value) for row, values in zip(boxes, cells)
                            for box, value in zip(row, values) if box is not None
                        )
                        continue
                    native_notes = []
                    if aligned and not page_has_rotated_text and not any(
                        _garbled_table_cell(c or "") for row in cells for c in row
                    ):
                        native_notes = review_native_cells(native_review, page, boxes, cells)
                    kept = [i for i, row in enumerate(cells) if any((c or "").strip() for c in row)]
                    cells = [[c or "" for c in cells[i]] for i in kept]
                    if len(cells) < min_rows:
                        continue
                    if max((len(row) for row in cells), default=0) < min_cols:
                        continue
                    bbox = tuple(float(value) for value in table.bbox)
                    result = _PdfTable(bbox=bbox, cells=cells)  # type: ignore[arg-type]
                    if native_notes:
                        row_map = {source: target for target, source in enumerate(kept)}
                        result.native_notes = [
                            dict(note, source_row_index=note["row_index"],
                                 row_index=row_map.get(note["row_index"]))
                            for note in native_notes
                        ]
                    if aligned and ocr_table_fn is not None:
                        ocr_table_fn(page, result, [boxes[i] for i in kept], index, len(tables) + 1, native_review)
                        verify_visual_blanks(native_review, page, result)
                    tables.append(result)
                    table_bboxes.append(bbox)  # type: ignore[arg-type]
            needs_words = (
                word_page_numbers is None
                or index in word_page_numbers
                or figure_page_numbers is None
                or index in figure_page_numbers
            )
            if figure_page_numbers is None or index in figure_page_numbers:
                if needs_words:
                    try:
                        page_words = list(page.extract_words() or [])
                    except Exception:
                        page_words = []
                else:
                    page_words = []
                figure_regions = _extract_pdf_figure_regions(
                    page,
                    page_number=index,
                    table_bboxes=table_bboxes,
                    words=page_words,
                )
            else:
                figure_regions = []
                if needs_words:
                    try:
                        page_words = list(page.extract_words() or [])
                    except Exception:
                        page_words = []
                else:
                    page_words = []

            column_count_hint = _estimate_column_count(page, words=page_words)
            text_without_tables: str | None
            layout_reading_order_applied = False
            layout_reading_order_strategy: str | None = None
            ocr_attempt_reason: str | None = None
            ocr_fallback_reason: str | None = None
            ocr_acceptance_reason: str | None = None
            ocr_rejection_reason: str | None = None
            ocr_error_reason: str | None = None
            ocr_timings = _OcrStageTimings()
            ocr_lines: list[dict[str, Any]] = []
            try:
                if layout_reading_order_enabled and _should_rebuild_multi_column_text(page, column_count_hint=column_count_hint):
                    text_without_tables = _extract_text_by_columns(
                        page,
                        table_bboxes,
                        column_count=column_count_hint,
                    )
                    layout_reading_order_applied = True
                    layout_reading_order_strategy = "column-reflow"
                elif table_bboxes:
                    text_without_tables = _extract_text_excluding_bboxes(page, table_bboxes)
                else:
                    text_without_tables = page.extract_text() or ""
            except Exception:
                text_without_tables = None
            native_symbol_mappings: list[dict[str, Any]] = []
            if text_without_tables is not None:
                text_without_tables, native_symbol_mappings = _normalize_pdf_symbol_text(
                    page,
                    text_without_tables,
                    excluded_bboxes=table_bboxes,
                )
            layout_elapsed_s = round(time.monotonic() - page_started, 6)
            native_text_token_count = _estimate_token_count(text_without_tables)
            final_text_token_count = native_text_token_count

            check_native = (ocr_page_text_fn is not None and preserve_native_fn is not None
                            and not recovered_prose and column_count_hint == 1)
            native_body = text_without_tables
            native_script_verified = bool(
                check_native and preserve_native_fn(native_review, page, native_body, table_bboxes)
            )
            if ocr_page_text_fn is not None and not native_script_verified:
                # Check page-level OCR cache before running expensive OCR.
                _cache_hit_text: str | None = None
                _cache_hit_lines: list[dict[str, Any]] = []
                if ocr_cache is not None and ocr_cache.enabled:
                    _cache_hit_entry = ocr_cache.get_entry(
                        file_path=file_path,
                        page_number=index,
                        provider_tag=cache_provider_tag,
                        options_repr=cache_options_repr,
                    )
                    if _cache_hit_entry is not None:
                        cached_text = _cache_hit_entry.get("text")
                        cached_lines = _cache_hit_entry.get("lines")
                        if isinstance(cached_text, str) and isinstance(cached_lines, list) and cached_lines:
                            _cache_hit_text = cached_text
                            _cache_hit_lines = [
                                dict(line)
                                for line in cached_lines
                                if isinstance(line, Mapping)
                            ]
                if _cache_hit_text is not None:
                    _cache_hit_text, native_symbol_mappings = _normalize_pdf_symbol_text(
                        page,
                        _cache_hit_text,
                        excluded_bboxes=table_bboxes,
                    )
                    _cache_hit_lines, line_symbol_mappings = _normalize_pdf_symbol_line_records(
                        page,
                        _cache_hit_lines,
                    )
                    native_symbol_mappings = _merge_symbol_mapping_evidence(
                        native_symbol_mappings,
                        line_symbol_mappings,
                    )
                    text_without_tables = _cache_hit_text
                    ocr_lines = _cache_hit_lines
                    ocr_attempt_reason = "cid_dense"
                    ocr_fallback_reason = "cid_dense"
                    ocr_acceptance_reason = "cache_hit"
                else:
                    recovered_text, ocr_attempt_reason, ocr_error_reason, ocr_timings = ocr_page_text_fn(
                        page,
                        table_bboxes,
                        column_count_hint,
                        text_without_tables,
                    )
                    if recovered_text:
                        if review_body_fn and column_count_hint == 1:
                            recovered_text = review_body_fn(
                                native_review, page, table_bboxes, recovered_text, ocr_timings,
                            )
                        recovered_text, recovered_symbol_mappings = _normalize_pdf_symbol_text(
                            page,
                            recovered_text,
                            excluded_bboxes=table_bboxes,
                        )
                        native_symbol_mappings = _merge_symbol_mapping_evidence(
                            native_symbol_mappings,
                            recovered_symbol_mappings,
                        )
                        text_without_tables = recovered_text
                        ocr_fallback_reason = ocr_attempt_reason
                        regions_enhanced = int(getattr(ocr_timings, "regions_enhanced", 0) or 0)
                        ocr_acceptance_reason = (
                            "regions_enhanced" if regions_enhanced else "fallback_applied"
                        )
                        ocr_lines = _ocr_line_records_for_page(
                            getattr(ocr_timings, "ocr_lines", ()) or (),
                            page_number=index,
                            page=page,
                        )
                        # Persist to cache for future runs.  A region-enhanced page
                        # is not cached: its text mixes the page's own lines with the
                        # recovered ones, and an entry keyed only by the OCR identity
                        # would keep serving that mixture after the native extractor
                        # changed.
                        if (
                            ocr_cache is not None
                            and ocr_cache.enabled
                            and not regions_enhanced
                            and not getattr(ocr_timings, "ocr_region_failures", None)
                            and not getattr(ocr_timings, "ocr_region_evidence", None)
                            and getattr(ocr_timings, "verified_native_lines", None) is None
                        ):
                            ocr_cache.put(
                                file_path=file_path,
                                page_number=index,
                                provider_tag=cache_provider_tag,
                                text=recovered_text,
                                lines=ocr_lines,
                                options_repr=cache_options_repr,
                            )
                    elif ocr_attempt_reason is not None:
                        ocr_rejection_reason = ocr_error_reason or "quality_not_improved"
                        readable = getattr(ocr_timings, "verified_native_lines", None)
                        if readable is not None:
                            # No OCR success: keep the rejection and recover only
                            # the readable, visible part of the broken layer.
                            native = _merge_native_and_ocr_lines(
                                native_lines=readable, ocr_lines=(), replaced=(),
                            )
                            ocr_lines = _ocr_line_records_for_page(native, page_number=index, page=page)
                            text_without_tables = _text_from_merged_lines(
                                native, column_count_hint=column_count_hint,
                                page_width=page.width, page_height=page.height,
                            )

            # Reconcile after cache reads as well. The cache stores the OCR
            # result, never a mixture tied to this native extractor.
            if (check_native and not tables and ocr_lines and not native_symbol_mappings
                    and not any(row.get("numeric_native_verified") for row in ocr_lines)
                    and ocr_acceptance_reason in ("cache_hit", "fallback_applied")
                    and not getattr(ocr_timings, "ocr_region_failures", None) and getattr(page, "images", ())
                    and preserve_native_fn(native_review, page, native_body, separate_images=True)):
                mixed = _separate_illustration_lines(page, native_body, ocr_lines)
                if mixed:
                    ocr_lines = _ocr_line_records_for_page(mixed, page_number=index, page=page)
                    text_without_tables = _text_from_merged_lines(ocr_lines)
                    native_script_verified = True
                    ocr_acceptance_reason = "regions_enhanced"
            if recovered_prose and ocr_fallback_reason and reconcile_prose(
                recovered_prose, ocr_lines, ocr_timings.ocr_region_failures,
            ):
                text_without_tables = _text_from_merged_lines(
                    ocr_lines, column_count_hint=column_count_hint,
                    page_width=page.width, page_height=page.height,
                )
            if (recovered_prose or native_script_verified) and not ocr_lines and ocr_attempt_reason is None:
                body = _filter_page_excluding_bboxes(page, table_bboxes) if table_bboxes else page
                extract = getattr(body, "extract_text_lines", None)
                if callable(extract):
                    native = [
                        {"text": line["text"], "source_kind": "pdf_native_text",
                         "bbox": (line["x0"], line["top"], line["x1"], line["bottom"])}
                        for line in extract(return_chars=False) or ()
                    ]
                    ocr_lines = _ocr_line_records_for_page(native, page_number=index, page=page)

            final_text_token_count = _estimate_token_count(text_without_tables)

            table_breaks = ()
            native_body_clip = None
            if (layout_reading_order_enabled and column_count_hint == 1 and not layout_reading_order_applied
                    and tables and not figure_regions and not ocr_lines and not ocr_fallback_reason
                    and text_without_tables and not getattr(page, "rotation", 0)):
                try:
                    body = _filter_page_excluding_bboxes(page, table_bboxes)
                    body, clip = review_clipped_body(native_review, page, body, table_bboxes, text_without_tables)
                    checked_text = body.extract_text() if clip else text_without_tables
                    table_breaks = native_table_breaks(
                        checked_text, body.extract_text_lines(return_chars=False), table_bboxes
                    )
                    if table_breaks and clip:
                        native_body_clip = clip
                        text_without_tables = checked_text
                        final_text_token_count = _estimate_token_count(checked_text)
                except (AttributeError, KeyError, TypeError, ValueError):
                    # Coordinate-aware extraction is optional on older PDF backends.
                    table_breaks = ()

            figure_breaks: dict[tuple[float, float, float, float], int] = {}
            extract_lines = getattr(page, "extract_text_lines", None)
            if (
                layout_reading_order_enabled
                and column_count_hint == 1
                and figure_regions
                and not tables
                and ocr_fallback_reason is None
                and text_without_tables
                and callable(extract_lines)
            ):
                try:
                    lines = extract_lines(return_chars=False) or []
                except (TypeError, ValueError):
                    # Older backends may not support the coordinate-aware line API.
                    lines = []
                if lines:
                    figure_breaks = _find_figure_text_breaks(
                        text_without_tables,
                        lines=lines,
                        figure_bboxes=[figure.bbox for figure in figure_regions],
                        page_width=float(page.width or 0.0),
                        page_height=float(page.height or 0.0),
                    )

            layouts.append(
                _PageLayout(
                    page_number=index,
                    width=float(page.width or 0.0),
                    height=float(page.height or 0.0),
                    rotation=_coerce_page_rotation(getattr(page, "rotation", 0)),
                    text_without_tables=text_without_tables,
                    tables=tables,
                    figure_regions=figure_regions,
                    figure_text_breaks=figure_breaks,
                    table_breaks=table_breaks,
                    native_body_clip=native_body_clip,
                    column_count_hint=column_count_hint,
                    layout_reading_order_applied=layout_reading_order_applied,
                    layout_reading_order_strategy=layout_reading_order_strategy,
                    layout_reading_order_confidence=_layout_reading_order_confidence(
                        text_without_tables=text_without_tables,
                        column_count_hint=column_count_hint,
                        layout_reading_order_applied=layout_reading_order_applied,
                        layout_reading_order_strategy=layout_reading_order_strategy,
                        table_count=len(tables),
                        figure_count=len(figure_regions),
                    ),
                    layout_elapsed_s=layout_elapsed_s,
                    ocr_attempt_reason=ocr_attempt_reason,
                    ocr_fallback_reason=ocr_fallback_reason,
                    ocr_acceptance_reason=ocr_acceptance_reason,
                    ocr_rejection_reason=ocr_rejection_reason,
                    ocr_error_reason=ocr_error_reason,
                    ocr_region_failures=getattr(ocr_timings, "ocr_region_failures", []),
                    ocr_region_evidence=getattr(ocr_timings, "ocr_region_evidence", []),
                    native_script_verified=native_script_verified,
                    ocr_lines=ocr_lines,
                    native_text_token_count=native_text_token_count,
                    final_text_token_count=final_text_token_count,
                    ocr_engine_init_elapsed_s=ocr_timings.engine_init_elapsed_s,
                    ocr_render_elapsed_s=ocr_timings.render_elapsed_s,
                    ocr_input_prepare_elapsed_s=ocr_timings.input_prepare_elapsed_s,
                    ocr_engine_exec_elapsed_s=ocr_timings.engine_exec_elapsed_s,
                    ocr_call_elapsed_s=ocr_timings.call_elapsed_s,
                    ocr_provider_elapsed_s=ocr_timings.provider_elapsed_s,
                    ocr_provider_det_elapsed_s=ocr_timings.provider_det_elapsed_s,
                    ocr_provider_cls_elapsed_s=ocr_timings.provider_cls_elapsed_s,
                    ocr_provider_rec_elapsed_s=ocr_timings.provider_rec_elapsed_s,
                    ocr_provider_crop_count=ocr_timings.provider_crop_count,
                    ocr_provider_cls_rotate_positive_count=ocr_timings.provider_cls_rotate_positive_count,
                    ocr_provider_cls_rotate_high_count=ocr_timings.provider_cls_rotate_high_count,
                    ocr_postprocess_elapsed_s=ocr_timings.postprocess_elapsed_s,
                    ocr_total_elapsed_s=ocr_timings.total_elapsed_s,
                    native_symbol_glyph_mappings=native_symbol_mappings,
                )
            )
    # Rebuild the same source-bound layout on fresh OCR and both cache paths.
    for layout in layouts:
        if not layout.ocr_lines:
            continue
        grid = layout.ocr_lines[0].pop("_scan_grid", None)
        scan_page = layout.ocr_lines[0].pop("_scan_page", False)
        if layout.tables or layout.ocr_acceptance_reason == "regions_enhanced":
            continue
        if grid:
            xs, ys = grid
            if len(xs) <= min_cols or len(ys) <= min_rows:
                continue
            bound = grid_cells(layout.ocr_lines, xs, ys)
            if bound:
                cells, located, outside = bound
                layout.tables.append(_PdfTable(
                    (xs[0], ys[0], xs[-1], ys[-1]), cells, located, scan_grid=True
                ))
                layout.ocr_lines = outside
                layout.text_without_tables = "\n\n".join(line["text"] for line in outside)
            continue
        if layout_reading_order_enabled and layout.column_count_hint == 1 and scan_page:
            groups = column_groups(layout.ocr_lines, layout.width, layout.height)
            if groups:
                layout.column_count_hint = 2
                layout.layout_reading_order_applied = True
                layout.layout_reading_order_strategy = "ocr-column-reflow"
                layout.layout_reading_order_confidence = None
                layout.ocr_lines = [line for group in groups for line in group]
                layout.text_without_tables = "\n\n".join(
                    "\n".join(line["text"] for line in group) for group in groups
                )
    _filter_repeated_pdf_figure_regions(layouts)
    group_fragment_evidence(layouts)
    for layout in layouts:
        _isolate_background_lines(layout)
    return layouts


def _attach_page_layout_metadata(metadata: dict[str, Any], page_layout: _PageLayout) -> None:
    metadata["page_width"] = page_layout.width
    metadata["page_height"] = page_layout.height
    metadata["layout_source"] = "pdfplumber"
    metadata["column_count_hint"] = page_layout.column_count_hint
    metadata["layout_reading_order_applied"] = page_layout.layout_reading_order_applied
    if page_layout.layout_reading_order_strategy is not None:
        metadata["layout_reading_order_strategy"] = page_layout.layout_reading_order_strategy
    layout_reading_order_confidence = getattr(page_layout, "layout_reading_order_confidence", None)
    if isinstance(layout_reading_order_confidence, (int, float)):
        metadata["layout_reading_order_confidence"] = round(
            max(0.0, min(1.0, float(layout_reading_order_confidence))),
            4,
        )
    metadata["layout_elapsed_s"] = page_layout.layout_elapsed_s
    if page_layout.ocr_attempt_reason is not None:
        metadata["ocr_attempted"] = True
        metadata["ocr_attempt_reason"] = page_layout.ocr_attempt_reason
    if page_layout.ocr_fallback_reason is not None:
        metadata["ocr_fallback_used"] = True
        metadata["ocr_fallback_reason"] = page_layout.ocr_fallback_reason
    _ocr_acceptance_reason = getattr(page_layout, "ocr_acceptance_reason", None)
    if _ocr_acceptance_reason is not None:
        metadata["ocr_acceptance_reason"] = _ocr_acceptance_reason
    _ocr_rejection_reason = getattr(page_layout, "ocr_rejection_reason", None)
    if _ocr_rejection_reason is not None:
        metadata["ocr_rejection_reason"] = _ocr_rejection_reason
    if page_layout.ocr_error_reason is not None:
        metadata["ocr_error_reason"] = page_layout.ocr_error_reason
    if getattr(page_layout, "ocr_region_failures", None):
        metadata["ocr_region_failures"] = page_layout.ocr_region_failures
    if getattr(page_layout, "ocr_region_evidence", None):
        metadata["ocr_region_evidence"] = page_layout.ocr_region_evidence
    if getattr(page_layout, "native_body_clip", None):
        metadata["native_body_clip"] = page_layout.native_body_clip
    if getattr(page_layout, "native_script_verified", False):
        metadata["native_script_verified"] = True
    if getattr(page_layout, "unassigned_ocr_reviews", None):
        metadata["unassigned_ocr_reviews"] = page_layout.unassigned_ocr_reviews
    if page_layout.ocr_attempt_reason is not None and page_layout.ocr_fallback_reason is None:
        metadata["ocr_rejected"] = True
    metadata["native_text_token_count"] = int(getattr(page_layout, "native_text_token_count", 0))
    metadata["final_text_token_count"] = int(getattr(page_layout, "final_text_token_count", 0))
    symbol_mappings = getattr(page_layout, "native_symbol_glyph_mappings", ()) or ()
    if symbol_mappings:
        metadata["native_symbol_glyph_mappings"] = [
            dict(mapping) for mapping in symbol_mappings if isinstance(mapping, Mapping)
        ]
    if page_layout.ocr_engine_init_elapsed_s > 0.0:
        metadata["ocr_engine_init_elapsed_s"] = page_layout.ocr_engine_init_elapsed_s
    if page_layout.ocr_render_elapsed_s > 0.0:
        metadata["ocr_render_elapsed_s"] = page_layout.ocr_render_elapsed_s
    input_prepare_elapsed_s = getattr(page_layout, "ocr_input_prepare_elapsed_s", 0.0)
    if input_prepare_elapsed_s > 0.0:
        metadata["ocr_input_prepare_elapsed_s"] = input_prepare_elapsed_s
    engine_exec_elapsed_s = getattr(page_layout, "ocr_engine_exec_elapsed_s", 0.0)
    if engine_exec_elapsed_s > 0.0:
        metadata["ocr_engine_exec_elapsed_s"] = engine_exec_elapsed_s
    if page_layout.ocr_call_elapsed_s > 0.0:
        metadata["ocr_call_elapsed_s"] = page_layout.ocr_call_elapsed_s
    if page_layout.ocr_provider_elapsed_s > 0.0:
        metadata["ocr_provider_elapsed_s"] = page_layout.ocr_provider_elapsed_s
    provider_det_elapsed_s = getattr(page_layout, "ocr_provider_det_elapsed_s", 0.0)
    if provider_det_elapsed_s > 0.0:
        metadata["ocr_provider_det_elapsed_s"] = provider_det_elapsed_s
    provider_cls_elapsed_s = getattr(page_layout, "ocr_provider_cls_elapsed_s", 0.0)
    if provider_cls_elapsed_s > 0.0:
        metadata["ocr_provider_cls_elapsed_s"] = provider_cls_elapsed_s
    provider_rec_elapsed_s = getattr(page_layout, "ocr_provider_rec_elapsed_s", 0.0)
    if provider_rec_elapsed_s > 0.0:
        metadata["ocr_provider_rec_elapsed_s"] = provider_rec_elapsed_s
    provider_crop_count = int(getattr(page_layout, "ocr_provider_crop_count", 0) or 0)
    if provider_crop_count > 0:
        metadata["ocr_provider_crop_count"] = provider_crop_count
    provider_cls_rotate_positive_count = int(
        getattr(page_layout, "ocr_provider_cls_rotate_positive_count", 0) or 0
    )
    if provider_cls_rotate_positive_count > 0:
        metadata["ocr_provider_cls_rotate_positive_count"] = provider_cls_rotate_positive_count
    provider_cls_rotate_high_count = int(
        getattr(page_layout, "ocr_provider_cls_rotate_high_count", 0) or 0
    )
    if provider_cls_rotate_high_count > 0:
        metadata["ocr_provider_cls_rotate_high_count"] = provider_cls_rotate_high_count
    if page_layout.ocr_postprocess_elapsed_s > 0.0:
        metadata["ocr_postprocess_elapsed_s"] = page_layout.ocr_postprocess_elapsed_s
    if page_layout.ocr_total_elapsed_s > 0.0:
        metadata["ocr_total_elapsed_s"] = page_layout.ocr_total_elapsed_s


def _ocr_line_records_for_page(
    lines: Sequence[Mapping[str, Any]],
    *,
    page_number: int,
    page: Any = None,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    prefix = f"p{page_number}:"
    used_ids: set[str] = set()
    for fallback_index, line in enumerate(lines, start=1):
        if not isinstance(line, Mapping):
            continue
        record = dict(line)
        if page is not None and record.get("source_kind") == "pdf_native_text" and record.get("bbox"):
            # A broken text layer can extend beyond the crop box. Keep the
            # text for review without publishing an invisible highlight.
            visible = _visible_ocr_regions(page, [record.pop("bbox")])
            if visible:
                record["bbox"] = visible[0]
        local_line_id = str(record.get("line_id") or f"ocr-l{fallback_index}")
        record["line_id"] = (
            local_line_id
            if local_line_id.startswith(prefix)
            else f"{prefix}{local_line_id}"
        )
        # Each region starts its local numbering at one.
        if record["line_id"] in used_ids:
            record["line_id"] = f"{record['line_id']}:row{fallback_index}"
        used_ids.add(record["line_id"])
        record["page_number"] = page_number
        records.append(record)
    return records


def _ocr_text_spans(text, lines):
    """Require a complete ordered mapping, including repeated identical lines."""
    spans = []
    offset = 0
    for line in lines:
        value = line["text"].strip()
        while offset < len(text) and text[offset].isspace():
            offset += 1
        if not value or not text.startswith(value, offset):
            return None
        spans.append((offset, offset + len(value)))
        offset += len(value)
    return spans if not text[offset:].strip() else None


def _apply_verified_numbers(text, lines):
    verified = [i for i, line in enumerate(lines) if line.get("numeric_native_verified")
                and line.get("review_reason") == "ocr_numeric_conflict"]
    if not verified:
        return text
    spans = _ocr_text_spans(text, lines)
    if not spans:
        return text
    for i in reversed(verified):
        line = lines[i]
        start, end = spans[i]
        original = line["text"]
        value = line.pop("review_candidate")
        text = text[:start] + value + text[end:]
        line.pop("review_reason")
        line.update(text=value, ocr_original=original, source_kind="pdf_native_text",
                    ocr_original_confidence=line.pop("confidence", None))
    return text


def _insert_gap_lines(text, lines, recovered):
    """Insert between adjacent source rows without reflowing the rest of the page."""
    spans = _ocr_text_spans(text, lines)
    if not spans or not all(row.get("bbox") for row in lines):
        return None
    slots = {}
    for row in recovered:
        _, top, _, bottom = row["bbox"]
        gaps = [i for i in range(1, len(lines))
                if lines[i-1]["bbox"][3] <= top < bottom <= lines[i]["bbox"][1]]
        if len(gaps) != 1 or gaps[0] in slots:
            return None
        slots[gaps[0]] = row
    merged = list(lines)
    for i in sorted(slots, reverse=True):
        left, right = spans[i-1][1], spans[i][0]
        merged.insert(i, slots[i])
        text = text[:left] + "\n\n" + slots[i]["text"] + "\n\n" + text[right:]
    return text, merged


def _isolate_background_lines(layout):
    """Keep disputed slanted artwork readings out of horizontal prose."""
    lines = layout.ocr_lines
    indices = [i for i, line in enumerate(lines) if line.get("background_angle")
               and line.get("fragment_disagreement") and line.get("fragment_pages", 0) >= 3
               and line.get("review_reason") == "ocr_unconfirmed_fragment"]
    if not indices or len(indices) == len(lines):
        return
    text = layout.text_without_tables or ""
    spans = _ocr_text_spans(text, lines)
    if not spans:
        return
    for i in reversed(indices):
        start, end = spans[i]
        text = text[:start] + text[end:]
    layout.text_without_tables = text.strip()
    layout.final_text_token_count = _estimate_token_count(layout.text_without_tables)
    for i in indices:
        layout.unassigned_ocr_reviews.append(dict(lines[i], background_excluded=True))
    layout.ocr_lines = [line for i, line in enumerate(lines) if i not in indices]


def _retain_unassigned_reviews(layout, located_lines):
    """Paragraph splitting or header removal must not lose a flagged source line."""
    rows = getattr(layout, "ocr_lines", ()) or ()
    evidence = getattr(layout, "ocr_region_evidence", ()) or ()
    if not evidence and not any(row.get("review_reason") or row.get("ocr_original") for row in rows):
        return
    assigned = {line.get("line_id") for group in located_lines for line in group}
    missing = [row for row in rows if row.get("review_reason") and row.get("line_id") not in assigned]
    for row in rows:
        if row.get("numeric_native_verified") and row.get("ocr_original") and row.get("line_id") not in assigned:
            missing.append(dict(row, review_reason="ocr_numeric_conflict"))
    if missing:
        layout.unassigned_ocr_reviews = [*getattr(layout, 'unassigned_ocr_reviews', ()), *missing]
    if not evidence:
        return
    boxes = {tuple(line["bbox"]) for group in located_lines for line in group if line.get("bbox")}
    retained = []
    for item in evidence:
        required = [item["bbox"]] if item["reason"] == "recovered_text" else item.get("line_bboxes", ())
        if all(tuple(box) in boxes for box in required):
            retained.append(item)
        else:
            layout.ocr_region_failures.append({
                "bbox": item["bbox"], "reason": "unrecovered_text", "region_reason": "line_not_located",
            })
    layout.ocr_region_evidence = retained


def _compact_ocr_locator_text(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or ""))


def _ocr_lines_by_paragraph(
    paragraphs: Sequence[str],
    lines: Sequence[Mapping[str, Any]],
) -> list[list[dict[str, Any]]]:
    """Match complete line runs. Repeated labels need page-order evidence."""

    result: list[list[dict[str, Any]]] = [[] for _ in paragraphs]
    if not lines:
        return result
    records = [
        dict(line) for line in lines
        if isinstance(line, Mapping) and str(line.get("text") or "").strip()
    ]
    texts = [_compact_ocr_locator_text(line["text"]) for line in records]
    targets = [_compact_ocr_locator_text(p) for p in paragraphs]
    source = "".join(texts)
    boundaries = {0: 0}
    offset = 0
    for index, text in enumerate(texts, 1):
        offset += len(text)
        boundaries[offset] = index

    body = "".join(targets)
    aligned = source == body
    offset = 0
    for index, target in enumerate(targets):
        if not target:
            continue
        if aligned:
            start = offset
            offset += len(target)
        else:
            # Stripping or reordering can invalidate paragraph indices. A
            # fragment or ambiguous match must fall back to page precision.
            start = source.find(target)
            if start < 0 or source.find(target, start + 1) >= 0 or body.count(target) > 1:
                continue
        end = start + len(target)
        if start in boundaries and end in boundaries:
            result[index] = records[boundaries[start]:boundaries[end]]
    return result


def _bbox_union_from_line_records(
    lines: Sequence[Mapping[str, Any]],
) -> tuple[float, float, float, float] | None:
    bboxes: list[tuple[float, float, float, float]] = []
    for line in lines:
        raw = line.get("bbox")
        if not isinstance(raw, (list, tuple)) or len(raw) != 4:
            continue
        try:
            x0, top, x1, bottom = (float(value) for value in raw)
        except (TypeError, ValueError):
            continue
        if x1 <= x0 or bottom <= top:
            continue
        bboxes.append((x0, top, x1, bottom))
    if not bboxes:
        return None
    return (
        min(item[0] for item in bboxes),
        min(item[1] for item in bboxes),
        max(item[2] for item in bboxes),
        max(item[3] for item in bboxes),
    )


def _layout_reading_order_confidence(
    *,
    text_without_tables: str | None,
    column_count_hint: int,
    layout_reading_order_applied: bool,
    layout_reading_order_strategy: str | None,
    table_count: int,
    figure_count: int,
) -> float | None:
    has_text = bool(str(text_without_tables or "").strip())
    if not has_text and table_count <= 0 and figure_count <= 0:
        return None

    if column_count_hint <= 1:
        return 0.98

    if not layout_reading_order_applied:
        return 0.58 if has_text else 0.64

    if str(layout_reading_order_strategy or "").strip().lower() == "column-reflow":
        return 0.9 if column_count_hint == 2 else 0.84
    return 0.86 if column_count_hint == 2 else 0.8


def _ocr_fallback_reason_for_page(
    text: str,
    *,
    min_cid_tokens: int,
    min_cid_char_ratio: float,
) -> str | None:
    return detect_page_garble_reason(
        text,
        min_cid_tokens=min_cid_tokens,
        min_cid_char_ratio=min_cid_char_ratio,
    )


def _normalize_ocr_provider_timings(provider_elapsed: Any) -> tuple[float, float, float, float]:
    if isinstance(provider_elapsed, Mapping):
        try:
            total_elapsed_s = float(
                provider_elapsed.get(
                    "elapsed",
                    provider_elapsed.get("elapsed_s", provider_elapsed.get("provider_elapsed_s", 0.0)),
                )
            )
        except (TypeError, ValueError):
            total_elapsed_s = 0.0
        try:
            det_elapsed_s = float(
                provider_elapsed.get("det_elapsed_s", provider_elapsed.get("provider_det_elapsed_s", 0.0))
            )
        except (TypeError, ValueError):
            det_elapsed_s = 0.0
        try:
            cls_elapsed_s = float(
                provider_elapsed.get("cls_elapsed_s", provider_elapsed.get("provider_cls_elapsed_s", 0.0))
            )
        except (TypeError, ValueError):
            cls_elapsed_s = 0.0
        try:
            rec_elapsed_s = float(
                provider_elapsed.get("rec_elapsed_s", provider_elapsed.get("provider_rec_elapsed_s", 0.0))
            )
        except (TypeError, ValueError):
            rec_elapsed_s = 0.0
        if total_elapsed_s <= 0.0:
            total_elapsed_s = round(det_elapsed_s + cls_elapsed_s + rec_elapsed_s, 6)
        return total_elapsed_s, det_elapsed_s, cls_elapsed_s, rec_elapsed_s

    if isinstance(provider_elapsed, Sequence) and not isinstance(
        provider_elapsed,
        (str, bytes, bytearray),
    ):
        values: list[float] = []
        for item in provider_elapsed:
            try:
                values.append(float(item))
            except (TypeError, ValueError):
                continue
        if values:
            det_elapsed_s = values[0] if len(values) > 0 else 0.0
            cls_elapsed_s = values[1] if len(values) > 1 else 0.0
            rec_elapsed_s = values[2] if len(values) > 2 else 0.0
            return round(sum(values), 6), det_elapsed_s, cls_elapsed_s, rec_elapsed_s

    try:
        return float(provider_elapsed), 0.0, 0.0, 0.0
    except (TypeError, ValueError):
        return 0.0, 0.0, 0.0, 0.0


def _normalize_ocr_provider_counts(provider_elapsed: Any) -> tuple[int, int, int]:
    if not isinstance(provider_elapsed, Mapping):
        return 0, 0, 0

    def _as_int(*keys: str) -> int:
        for key in keys:
            raw_value = provider_elapsed.get(key)
            try:
                return int(raw_value)
            except (TypeError, ValueError):
                continue
        return 0

    return (
        _as_int("crop_count", "provider_crop_count"),
        _as_int("cls_rotate_positive_count", "provider_cls_rotate_positive_count"),
        _as_int("cls_rotate_high_count", "provider_cls_rotate_high_count"),
    )


def _ocr_stage_lines_from_image(
    rendered: Any,
    *,
    page: Any,
    engine: Any,
    confidence_threshold: float,
    column_count_hint: int,
    merge_line_gap_ratio: float,
    timings: _OcrStageTimings,
    full_pdf_page: bool = False,
    table_cell: bool = False,
    origin: tuple[float, float] = (0.0, 0.0),
    source_width: float | None = None,
    source_height: float | None = None,
) -> tuple[list[str], str | None]:
    """Run the OCR engine on a rendered image and post-process its lines.

    Shared by the whole-page fallback and by region enhancement, so both read the
    engine result the same way and report the same stage timings.
    """

    try:
        import numpy as np  # type: ignore
    except ImportError:
        return [], "ocr_dependencies_missing"

    call_started = time.monotonic()
    prepare_started = time.monotonic()
    try:
        ocr_input = _prepare_ocr_input_image(rendered, engine=engine)
        ocr_array = np.array(ocr_input)
        timings.input_prepare_elapsed_s = round(time.monotonic() - prepare_started, 6)
    except Exception:
        timings.input_prepare_elapsed_s = round(time.monotonic() - prepare_started, 6)
        timings.call_elapsed_s = round(time.monotonic() - call_started, 6)
        timings.total_elapsed_s = round(
            timings.render_elapsed_s + timings.call_elapsed_s, 6
        )
        return [], "ocr_input_prepare_failed"

    engine_started = time.monotonic()
    try:
        if full_pdf_page and isinstance(engine, RapidOcrEngineAdapter):
            result, provider_elapsed = engine(ocr_array, full_pdf_page=True)
        else:
            result, provider_elapsed = engine(ocr_array)
    except Exception as exc:
        timings.engine_exec_elapsed_s = round(time.monotonic() - engine_started, 6)
        timings.call_elapsed_s = round(time.monotonic() - call_started, 6)
        timings.total_elapsed_s = round(
            timings.render_elapsed_s + timings.call_elapsed_s, 6
        )
        return [], _classify_ocr_error(exc)
    timings.engine_exec_elapsed_s = round(time.monotonic() - engine_started, 6)
    timings.call_elapsed_s = round(time.monotonic() - call_started, 6)
    (
        provider_elapsed_s,
        provider_det_elapsed_s,
        provider_cls_elapsed_s,
        provider_rec_elapsed_s,
    ) = _normalize_ocr_provider_timings(provider_elapsed)
    timings.provider_elapsed_s += provider_elapsed_s
    timings.provider_det_elapsed_s += provider_det_elapsed_s
    timings.provider_cls_elapsed_s += provider_cls_elapsed_s
    timings.provider_rec_elapsed_s += provider_rec_elapsed_s
    (
        crop_count,
        rotate_positive_count,
        rotate_high_count,
    ) = _normalize_ocr_provider_counts(provider_elapsed)
    timings.provider_crop_count += crop_count
    timings.provider_cls_rotate_positive_count += rotate_positive_count
    timings.provider_cls_rotate_high_count += rotate_high_count

    postprocess_started = time.monotonic()
    lines = _collect_ocr_lines(
        result,
        confidence_threshold=confidence_threshold,
        column_count_hint=column_count_hint,
        page_width=float(rendered.width),
    )
    if table_cell:
        ordered = _order_cell_words(lines)
        if ordered != lines:
            original = " ".join(word.text for word in lines)
            reordered = " ".join(word.text for word in ordered)
            if re.findall(r"\d+", original) != re.findall(r"\d+", reordered):
                timings.cell_original_reading = original
        lines = ordered
    line_groups = _group_ocr_line_groups(
        lines,
        merge_line_gap_ratio=merge_line_gap_ratio,
    )
    paragraphs = _ocr_paragraphs_from_line_groups(line_groups)
    records = _ocr_line_records(
        line_groups,
        rendered_width=float(rendered.width),
        rendered_height=float(rendered.height),
        page_width=float(page.width or 0.0),
        page_height=float(page.height or 0.0),
        origin=origin,
        source_width=source_width,
        source_height=source_height,
    )
    timings.ocr_lines.extend(records)
    timings.postprocess_elapsed_s = round(
        timings.postprocess_elapsed_s + (time.monotonic() - postprocess_started), 6
    )
    timings.total_elapsed_s = round(
        timings.render_elapsed_s + timings.call_elapsed_s + timings.postprocess_elapsed_s,
        6,
    )
    return paragraphs, None


def _ocr_center_in_box(row: Sequence[float], box: Sequence[float]) -> bool:
    return (box[0] <= (row[0] + row[2]) / 2 < box[2]
            and box[1] <= (row[1] + row[3]) / 2 < box[3])


def _displaced_cid_layer(
    page: Any, lines: Sequence[_PageTextLine], resolution: int,
) -> tuple[Any, list[_PageTextLine], list[tuple[float, float, float, float]]] | None:
    """Confirm unusable text coordinates before replacing region OCR with one page pass."""
    from collections import Counter

    # A literal "(cid:...)" typed in a document is not a missing PDF glyph.
    glyph = re.compile(r"\(cid:\d+\)")
    missing = Counter(token for line in lines for token in glyph.findall(line.text))
    if not missing or (
        sum(bool(glyph.search(line.text)) for line in lines) * 2 <= len(lines)
        and not has_offpage_cid_lines(page, lines)
    ):
        return None
    chars = getattr(page, "chars", ()) or ()
    if missing - Counter(str(c.get("text", "")) for c in chars if isinstance(c, Mapping)):
        return None
    bounds = (0, 0, page.width, page.height)
    # Non-zero origins and cropped pages require a different raster transform.
    if tuple(getattr(page, "bbox", bounds)) != bounds or tuple(getattr(page, "cropbox", None) or bounds) != bounds:
        return None
    try:
        raster = page.to_image(resolution=resolution).original.convert("RGB")
    except Exception:
        return None
    sx, sy = raster.width / page.width, raster.height / page.height
    readable = []
    damaged = []
    displaced = False
    for line in lines:
        visible = _visible_ocr_regions(page, [(line.x0, line.top, line.x1, line.bottom)])
        if not visible:
            displaced = True
            continue
        left, top, right, bottom = visible[0]
        pixels = (math.floor(left * sx), math.floor(top * sy),
                  math.ceil(right * sx), math.ceil(bottom * sy))
        if raster.crop(pixels).getextrema() == ((255, 255),) * 3:
            displaced = True
        elif glyph.search(line.text):
            damaged.append(visible[0])
        else:
            readable.append(line)
    return (raster, readable, damaged) if displaced else None


def _extract_ocr_text_from_page(
    page: Any,
    *,
    engine: Any,
    table_bboxes: Sequence[tuple[float, float, float, float]],
    resolution: int,
    confidence_threshold: float,
    column_count_hint: int,
    merge_line_gap_ratio: float,
    rendered: Any = None,
    check_line_gaps: bool = False,
) -> tuple[str | None, str | None, _OcrStageTimings]:
    timings = _OcrStageTimings()
    try:
        from PIL import Image, ImageDraw  # type: ignore
    except ImportError:
        return None, "ocr_dependencies_missing", timings

    render_started = time.monotonic()
    try:
        if rendered is None:
            rendered = page.to_image(resolution=resolution).original.convert("RGB")
    except Exception:
        timings.render_elapsed_s = round(time.monotonic() - render_started, 6)
        timings.total_elapsed_s = timings.render_elapsed_s
        return None, "ocr_render_failed", timings

    scan = (not table_bboxes and not getattr(page, "chars", None)
            and isinstance(rendered, Image.Image))
    grid = ruled_grid(rendered) if scan else None
    if grid and isinstance(engine, RapidOcrEngineAdapter) and resolution < 144:
        # Small cell glyphs suffer at preview resolution. Restrict the extra
        # render to confirmed grids; retain the original on a failed retry.
        try:
            sharper = page.to_image(resolution=144).original.convert("RGB")
            sharper_grid = ruled_grid(sharper)
            if sharper_grid:
                rendered, grid = sharper, sharper_grid
        except Exception:
            _LOGGER.debug("Higher-resolution scan grid unavailable", exc_info=True)
    if table_bboxes:
        draw = ImageDraw.Draw(rendered)
        scale_x = rendered.width / max(float(page.width or 1.0), 1.0)
        scale_y = rendered.height / max(float(page.height or 1.0), 1.0)
        for x0, top, x1, bottom in table_bboxes:
            draw.rectangle(
                (
                    x0 * scale_x,
                    top * scale_y,
                    x1 * scale_x,
                    bottom * scale_y,
                ),
                fill="white",
            )
    timings.render_elapsed_s = round(time.monotonic() - render_started, 6)

    paragraphs, error = _ocr_stage_lines_from_image(
        rendered,
        page=page,
        engine=engine,
        confidence_threshold=confidence_threshold,
        column_count_hint=column_count_hint,
        merge_line_gap_ratio=merge_line_gap_ratio,
        timings=timings,
        full_pdf_page=True,
    )
    if error is not None:
        return None, error, timings
    if not paragraphs:
        return None, "empty_ocr_text", timings
    if check_line_gaps and isinstance(engine, RapidOcrEngineAdapter):
        timings.ocr_region_failures.extend(find_missing_lines(
            page, rendered, timings.ocr_lines, getattr(engine, "text_recognizer", None), confidence_threshold,
            table_bboxes=table_bboxes,
        ))
    if scan and timings.ocr_lines:
        # Cache the raster evidence in PDF coordinates with the page records.
        if grid:
            xs, ys = grid
            timings.ocr_lines[0]["_scan_grid"] = (
                [x * float(page.width) / rendered.width for x in xs],
                [y * float(page.height) / rendered.height for y in ys],
            )
            if isinstance(engine, RapidOcrEngineAdapter) and callable(getattr(engine, "text_recognizer", None)):
                from .ocr_cell_context import recover_numeric_cells

                started = time.monotonic()
                recover_numeric_cells(
                    rendered, grid, timings.ocr_lines[0]["_scan_grid"],
                    timings.ocr_lines, engine.text_recognizer, confidence_threshold,
                )
                timings.engine_exec_elapsed_s += round(time.monotonic() - started, 6)
        else:
            timings.ocr_lines[0]["_scan_page"] = True
    return "\n\n".join(paragraphs), None, timings


def _visible_ocr_regions(
    page: Any,
    regions: Sequence[tuple[float, float, float, float]],
) -> list[tuple[float, float, float, float]]:
    """Use the same visible box for cropping, line replacement and OCR coordinates."""

    bounds = getattr(page, "bbox", None) or (0.0, 0.0, page.width, page.height)
    crop = getattr(page, "cropbox", None) or bounds
    left, top = max(bounds[0], crop[0]), max(bounds[1], crop[1])
    right, bottom = min(bounds[2], crop[2]), min(bounds[3], crop[3])
    visible = []
    for x0, y0, x1, y1 in regions:
        x0, y0 = max(x0, left), max(y0, top)
        x1, y1 = min(x1, right), min(y1, bottom)
        if x0 < x1 and y0 < y1:
            visible.append((x0, y0, x1, y1))
    return visible


def _extract_ocr_region_lines(
    page: Any,
    *,
    engine: Any,
    bbox: tuple[float, float, float, float],
    resolution: int,
    confidence_threshold: float,
    merge_line_gap_ratio: float,
    timings: _OcrStageTimings,
) -> tuple[list[dict[str, Any]], str | None]:
    """Read one region of a page, returning its lines in page coordinates."""

    render_started = time.monotonic()
    try:
        rendered = page.crop(bbox).to_image(resolution=resolution).original.convert("RGB")
    except Exception:
        return [], "ocr_render_failed"
    timings.render_elapsed_s = round(
        timings.render_elapsed_s + (time.monotonic() - render_started), 6
    )
    # A sliver at the page edge may round down to zero pixels.
    if not rendered.width or not rendered.height:
        return [], None
    left, top, right, bottom = map(float, bbox)
    sx = (right - left) / rendered.width
    sy = (bottom - top) / rendered.height

    def read_band(image, margin):
        before = len(timings.ocr_lines)
        _, error = _ocr_stage_lines_from_image(
            image, page=page, engine=engine, confidence_threshold=confidence_threshold,
            column_count_hint=1, merge_line_gap_ratio=merge_line_gap_ratio,
            timings=timings, origin=(left - margin * sx, top - margin * sy),
            source_width=image.width * sx, source_height=image.height * sy,
        )
        return list(timings.ocr_lines[before:]), error

    records, error = read_band(rendered, 0)
    if error is not None:
        return [], error
    if (
        not records and isinstance(engine, RapidOcrEngineAdapter)
        and rendered.width >= 8 * rendered.height and 8 <= rendered.height <= 96
    ):
        # A tight single-line band can touch the detector boundary. Add white
        # context only, never material from the adjacent row or table.
        from PIL import ImageOps

        pad = max(6, round(resolution / 24))
        before = len(timings.ocr_lines)
        retry, error = read_band(ImageOps.expand(rendered, border=pad, fill="white"), pad)
        del timings.ocr_lines[before:]
        if error:
            return [], error
        for record in retry:
            x0, y0, x1, y1 = record["bbox"]
            clipped = (max(left, x0), max(top, y0), min(right, x1), min(bottom, y1))
            if clipped[0] < clipped[2] and clipped[1] < clipped[3]:
                records.append(dict(record, bbox=clipped, padded_region_retry=True))
        timings.ocr_lines.extend(records)
    return records, None


#: Region enhancement is bounded: at most this many regions per page, covering at
#: most this fraction of the page.  Past that the whole page is read instead, so a
#: page is never re-read piece by piece without limit.
_OCR_MAX_REGIONS_PER_PAGE = 4
_OCR_MAX_REGION_AREA_RATIO = 0.6
#: A picture smaller than this share of the page is a logo or a bullet glyph, and
#: one larger than the maximum is the page raster itself: neither is a text insert.
_OCR_MIN_IMAGE_REGION_AREA_RATIO = 0.03
_OCR_MAX_IMAGE_REGION_AREA_RATIO = 0.5


def _boxes_overlap(left: Sequence[float], right: Sequence[float]) -> bool:
    if len(left) < 4 or len(right) < 4:
        return False
    return not (
        left[2] <= right[0] or left[0] >= right[2] or left[3] <= right[1] or left[1] >= right[3]
    )


def _lines_intersecting(
    lines: Sequence[_PageTextLine],
    bbox: Sequence[float],
) -> list[_PageTextLine]:
    if not bbox or len(bbox) < 4:
        return []
    x0, top, x1, bottom = (float(value) for value in bbox[:4])
    matched: list[_PageTextLine] = []
    for line in lines:
        line_bottom = line.bottom if line.bottom > line.top else line.top
        if line.x1 <= x0 or line.x0 >= x1 or line_bottom <= top or line.top >= bottom:
            continue
        matched.append(line)
    return matched


def _line_is_unusable(
    line: _PageTextLine,
    *,
    min_cid_tokens: int,
    min_cid_char_ratio: float,
) -> bool:
    """Whether a line's own text is not trustworthy.

    The page-level detector answers "is this page garbled".  A mixed page -- a
    scanned insert on a text page, or one column whose font has no mapping --
    needs the same question asked per line, because the rest of the page is fine
    and must not be re-read.
    """

    return (
        detect_page_garble_reason(
            line.text,
            min_cid_tokens=min_cid_tokens,
            min_cid_char_ratio=min_cid_char_ratio,
        )
        is not None
    )


def _normalize_pdf_symbol_text(
    page: Any,
    text: str,
    *,
    bbox: Sequence[float] | None = None,
    excluded_bboxes: Sequence[Sequence[float]] = (),
) -> tuple[str, list[dict[str, Any]]]:
    """Map only source-proven SymbolMT private glyphs to readable Unicode.

    A private-use codepoint is ambiguous without its PDF font.  Normalize it
    only when the extracted text count exactly matches the page's character
    records in the selected region and every matching record uses SymbolMT.
    The returned evidence keeps the original codepoint, font names, and boxes
    alongside the replacement so consumers can trace the native text.
    """

    required = {
        glyph: text.count(glyph)
        for glyph in _PDF_SYMBOL_PRIVATE_GLYPHS
        if glyph in text
    }
    if not required:
        return text, []
    try:
        chars = getattr(page, "chars", ()) or ()
    except Exception:
        return text, []

    mappings: list[dict[str, Any]] = []
    replacements: dict[str, str] = {}
    for glyph, text_count in required.items():
        source_chars: list[tuple[Mapping[str, Any], tuple[float, float, float, float]]] = []
        incomplete_source_record = False
        for char in chars:
            if not isinstance(char, Mapping) or str(char.get("text") or "") != glyph:
                continue
            try:
                char_bbox = tuple(float(char[key]) for key in ("x0", "top", "x1", "bottom"))
            except (KeyError, TypeError, ValueError):
                incomplete_source_record = True
                continue
            if not all(math.isfinite(value) for value in char_bbox) or char_bbox[2] <= char_bbox[0] or char_bbox[3] <= char_bbox[1]:
                incomplete_source_record = True
                continue
            if bbox is not None and not _boxes_overlap(bbox, char_bbox):
                continue
            if any(_boxes_overlap(char_bbox, excluded) for excluded in excluded_bboxes):
                continue
            source_chars.append((char, char_bbox))

        if incomplete_source_record or len(source_chars) != text_count:
            continue
        font_names = sorted({str(char.get("fontname") or "").strip() for char, _ in source_chars})
        if not font_names or any(
            font_name.rsplit("+", 1)[-1].strip().casefold() != "symbolmt"
            for font_name in font_names
        ):
            continue

        replacements[glyph] = _PDF_SYMBOL_UNICODE_MAP[glyph]
        mappings.append(
            {
                "source_codepoint": f"U+{ord(glyph):04X}",
                "source_font_names": font_names,
                "unicode_text": replacements[glyph],
                "count": text_count,
                "source_char_bboxes": [list(char_bbox) for _, char_bbox in source_chars],
            }
        )

    for source_glyph, unicode_text in replacements.items():
        text = text.replace(source_glyph, unicode_text)
    return text, mappings


def _merge_symbol_mapping_evidence(
    existing: Sequence[Mapping[str, Any]],
    additional: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Merge repeated evidence without counting the same native glyph twice."""

    merged: dict[str, dict[str, Any]] = {}
    for mapping in (*existing, *additional):
        if not isinstance(mapping, Mapping):
            continue
        key = str(mapping.get("source_codepoint") or "")
        if not key:
            continue
        current = merged.get(key)
        if current is None:
            current = dict(mapping)
            current["source_font_names"] = sorted(
                {str(name) for name in mapping.get("source_font_names", ()) if str(name)}
            )
            current["source_char_bboxes"] = [
                list(box) for box in mapping.get("source_char_bboxes", ()) if isinstance(box, (list, tuple))
            ]
            merged[key] = current
            continue
        current["count"] = max(int(current.get("count", 0)), int(mapping.get("count", 0)))
        current["source_font_names"] = sorted(
            {
                *current.get("source_font_names", ()),
                *(str(name) for name in mapping.get("source_font_names", ()) if str(name)),
            }
        )
        boxes = current.setdefault("source_char_bboxes", [])
        for box in mapping.get("source_char_bboxes", ()):
            if isinstance(box, (list, tuple)) and list(box) not in boxes:
                boxes.append(list(box))
    return list(merged.values())


def _normalize_pdf_symbol_line_records(
    page: Any,
    lines: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Normalize only located native lines, leaving OCR transcriptions intact."""

    normalized_lines: list[dict[str, Any]] = []
    mapping_evidence: list[dict[str, Any]] = []
    for raw_line in lines:
        if not isinstance(raw_line, Mapping):
            continue
        line = dict(raw_line)
        if str(line.get("source_kind") or "") == "pdf_native_text":
            bbox = line.get("bbox")
            if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
                try:
                    x0, top, x1, bottom = (float(value) for value in bbox[:4])
                except (TypeError, ValueError):
                    pass
                else:
                    if all(math.isfinite(value) for value in (x0, top, x1, bottom)) and x1 > x0 and bottom > top:
                        text, mappings = _normalize_pdf_symbol_text(
                            page,
                            str(line.get("text") or ""),
                            bbox=(x0, top, x1, bottom),
                        )
                        if mappings:
                            line["text"] = text
                            line["native_symbol_glyph_mappings"] = mappings
                            mapping_evidence = _merge_symbol_mapping_evidence(
                                mapping_evidence,
                                mappings,
                            )
        normalized_lines.append(line)
    return normalized_lines, mapping_evidence


def _is_verified_pdf_symbol_line(page: Any, line: _PageTextLine) -> bool:
    """Whether an isolated suspicious line contains only source-proven glyphs."""

    text = str(line.text or "").strip()
    required: dict[str, int] = {}
    for character in text:
        if character in _PDF_SYMBOL_PRIVATE_GLYPHS:
            required[character] = required.get(character, 0) + 1
        elif character not in _PDF_SYMBOL_LINE_CHARACTERS:
            return False
    if not required:
        return False

    _normalized, mappings = _normalize_pdf_symbol_text(
        page,
        text,
        bbox=(line.x0, line.top, line.x1, line.bottom),
    )
    mapped_counts = {
        str(mapping.get("source_codepoint")): int(mapping.get("count", 0))
        for mapping in mappings
    }
    return all(mapped_counts.get(f"U+{ord(glyph):04X}") == count for glyph, count in required.items())


def _merge_line_bands(
    boxes: Sequence[Sequence[float]],
    *,
    gap: float,
) -> list[tuple[float, float, float, float]]:
    """Merge line boxes into bands, so a region is not a one-line sliver."""

    ordered = sorted(
        ((float(box[0]), float(box[1]), float(box[2]), float(box[3])) for box in boxes),
        key=lambda item: (item[1], item[0]),
    )
    bands: list[list[float]] = []
    for x0, top, x1, bottom in ordered:
        if bands and top - bands[-1][3] <= gap:
            bands[-1][0] = min(bands[-1][0], x0)
            bands[-1][1] = min(bands[-1][1], top)
            bands[-1][2] = max(bands[-1][2], x1)
            bands[-1][3] = max(bands[-1][3], bottom)
            continue
        bands.append([x0, top, x1, bottom])
    return [(band[0], band[1], band[2], band[3]) for band in bands]


def _ocr_enhancement_regions(
    *,
    lines: Sequence[_PageTextLine],
    table_bboxes: Sequence[tuple[float, float, float, float]],
    page_width: float,
    page_height: float,
    min_cid_tokens: int | None = None,
    min_cid_char_ratio: float | None = None,
) -> list[tuple[float, float, float, float]]:
    """The parts of a mixed page that actually need OCR.

    Only lines whose own text cannot be trusted qualify.  A page whose text is
    fine therefore yields nothing, which is what keeps OCR off healthy pages, and
    a table's text is left to the table block instead of being copied into the
    page flow.
    """

    unusable = lines
    if min_cid_tokens is not None and min_cid_char_ratio is not None:
        unusable = [
            line for line in lines
            if _line_is_unusable(
                line, min_cid_tokens=min_cid_tokens, min_cid_char_ratio=min_cid_char_ratio
            )
        ]
    if not unusable:
        return []
    heights = [max(1.0, (line.bottom or line.top) - line.top) for line in unusable]
    median_height = sorted(heights)[len(heights) // 2]
    regions = _merge_line_bands(
        [(line.x0, line.top, line.x1, line.bottom or line.top) for line in unusable],
        gap=max(2.0, median_height * 1.5),
    )
    page_area = max(1.0, float(page_width) * float(page_height))
    kept: list[tuple[float, float, float, float]] = []
    covered_area = 0.0
    for region in regions:
        if any(_boxes_overlap(region, table_bbox) for table_bbox in table_bboxes):
            continue
        covered_area += max(0.0, region[2] - region[0]) * max(0.0, region[3] - region[1])
        kept.append(region)
    if (
        len(kept) > _OCR_MAX_REGIONS_PER_PAGE
        or covered_area / page_area > _OCR_MAX_REGION_AREA_RATIO
    ):
        # Most of the page needs reading anyway: one whole-page pass is cheaper
        # than several region renders and keeps the reading order intact.
        return []
    return kept


def _image_ocr_regions(
    *,
    page: Any,
    native_lines: Sequence[_PageTextLine],
    table_bboxes: Sequence[tuple[float, float, float, float]],
    page_width: float,
    page_height: float,
) -> list[tuple[float, float, float, float]]:
    """Picture regions that hold no text and are worth reading.

    A digital page can carry a scanned insert: a photographed nameplate, a
    stamped drawing.  No text layer exists for it, so the region enhancement that
    repairs unreadable *text* never sees it.  Only a picture with no page text on
    top of it qualifies -- an image behind text is a background or a watermark,
    and reading it would only duplicate what the page already says.  A region
    inside a table belongs to the table block, and a region covering most of the
    page is the page.
    """

    images = list(getattr(page, "images", ()) or ())
    if not images:
        return []
    page_area = max(1.0, float(page_width) * float(page_height))
    candidates: list[tuple[float, float, float, float]] = []
    for image in images:
        bbox = _image_bbox(image)
        if bbox is None:
            continue
        x0, top, x1, bottom = bbox
        width = max(0.0, x1 - x0)
        height = max(0.0, bottom - top)
        area = width * height
        if area <= 0.0 or area / page_area < _OCR_MIN_IMAGE_REGION_AREA_RATIO:
            continue
        if area / page_area > _OCR_MAX_IMAGE_REGION_AREA_RATIO:
            continue
        if any(_boxes_overlap(bbox, table_bbox) for table_bbox in table_bboxes):
            continue
        if any(
            _boxes_overlap((line.x0, line.top, line.x1, line.bottom or line.top), bbox)
            for line in native_lines
        ):
            continue
        candidates.append(bbox)
    candidates.sort(key=lambda box: (box[2] - box[0]) * (box[3] - box[1]), reverse=True)
    kept: list[tuple[float, float, float, float]] = []
    covered = 0.0
    for bbox in candidates[: _OCR_MAX_REGIONS_PER_PAGE]:
        covered += max(0.0, bbox[2] - bbox[0]) * max(0.0, bbox[3] - bbox[1])
        kept.append(bbox)
    return kept


def _image_bbox(image: Any) -> tuple[float, float, float, float] | None:
    """A picture's page box, from the mapping or object a reader exposes."""

    def value(name: str) -> Any:
        if isinstance(image, Mapping):
            return image.get(name)
        return getattr(image, name, None)

    try:
        x0 = float(value("x0"))
        x1 = float(value("x1"))
        top = float(value("top"))
        bottom = float(value("bottom"))
    except (TypeError, ValueError):
        return None
    if x1 <= x0 or bottom <= top:
        return None
    return (x0, top, x1, bottom)


def _native_page_lines(
    page: Any,
    *,
    table_bboxes: Sequence[tuple[float, float, float, float]],
) -> list[_PageTextLine]:
    """The page's own text lines, excluding anything inside a table."""

    lines = _page_text_lines(page)
    if not lines or not table_bboxes:
        return lines
    return [
        line
        for line in lines
        if not any(
            _boxes_overlap((line.x0, line.top, line.x1, line.bottom), box)
            for box in table_bboxes
        )
    ]


def _strip_pdf_page_furniture_lines(
    lines: Sequence[Mapping[str, Any]],
    *,
    page_width: float,
    page_height: float,
    protected_bboxes: Sequence[Sequence[float]] = (),
) -> list[dict[str, Any]]:
    """Drop short, semantic running identifiers/page markers at page edges.

    This is intentionally used only after region OCR succeeds. Geometry keeps
    ordinary in-page numeric content out of the rule, while table boxes remain
    protected even when they reach an edge.
    """
    if page_width <= 0.0 or page_height <= 0.0:
        return [dict(line) for line in lines]

    records: list[tuple[int, dict[str, Any], tuple[float, float, float, float], str]] = []
    kept: list[dict[str, Any]] = []
    removed_indices: set[int] = set()
    for index, raw_line in enumerate(lines):
        line = dict(raw_line)
        text = str(line.get("text") or "").strip()
        bbox = line.get("bbox")
        if not text or not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
            kept.append(line)
            continue
        try:
            x0, top, x1, bottom = (float(value) for value in bbox[:4])
        except (TypeError, ValueError):
            kept.append(line)
            continue
        if x1 <= x0 or bottom <= top:
            kept.append(line)
            continue
        protected = any(
            len(protected) >= 4 and _boxes_overlap(bbox, protected)
            for protected in protected_bboxes
        )
        records.append((index, line, (x0, top, x1, bottom), text))
        if protected:
            kept.append(line)
            continue

        compact = "".join(text.split())
        digit_ratio = sum(char.isdigit() for char in compact) / max(1, len(compact))
        top_identifier = (
            compact == text
            and 8 <= len(compact) <= 32
            and any(char.isdigit() for char in compact)
            and all(char.isdigit() or not char.isalnum() for char in compact)
            and digit_ratio >= 0.6
            and bottom <= page_height * 0.12
            and (x1 - x0) <= page_width * 0.35
            and x0 >= page_width * 0.25
            and x1 <= page_width * 0.75
        )
        short_edge_line = bottom - top <= max(16.0, page_height * 0.04)
        if short_edge_line and top_identifier:
            removed_indices.add(index)
            continue
        kept.append(line)

    footer_candidates = [
        (index, bbox, text)
        for index, _line, bbox, text in records
        if not any(
            len(protected) >= 4 and _boxes_overlap(bbox, protected)
            for protected in protected_bboxes
        )
        and bbox[1] >= page_height * 0.85
        and bbox[3] - bbox[1] <= max(16.0, page_height * 0.04)
        and len(text) <= 32
    ]
    footer_groups: list[list[tuple[int, tuple[float, float, float, float], str]]] = []
    for candidate in sorted(footer_candidates, key=lambda item: (item[1][1], item[1][0])):
        if not footer_groups:
            footer_groups.append([candidate])
            continue
        group = footer_groups[-1]
        boxes = [item[1] for item in group]
        left = min(box[0] for box in boxes)
        top = min(box[1] for box in boxes)
        right = max(box[2] for box in boxes)
        bottom = max(box[3] for box in boxes)
        x0, next_top, x1, next_bottom = candidate[1]
        combined_top = min(top, next_top)
        combined_bottom = max(bottom, next_bottom)
        adjacent = next_top <= bottom + max(18.0, page_height * 0.03)
        compact_band = combined_bottom - combined_top <= max(32.0, page_height * 0.07)
        compact_width = max(right, x1) - min(left, x0) <= page_width * 0.85
        if adjacent and compact_band and compact_width:
            group.append(candidate)
        else:
            footer_groups.append([candidate])

    for group in footer_groups:
        # Keep record boundaries so a page number at the end of one native
        # line cannot absorb the first date/revision digits from the next.
        combined_text = " ".join(text for _index, _bbox, text in group)
        if _is_pdf_page_date_marker(combined_text):
            removed_indices.update(index for index, _bbox, _text in group)

    if removed_indices:
        return [dict(line) for index, line in enumerate(lines) if index not in removed_indices]
    return kept


def _is_pdf_page_date_marker(value: str) -> bool:
    if len(value) > 80:
        return False
    normalized = re.sub(r"\s+", " ", value).strip().casefold()
    compact = normalized.replace(" ", "")
    page_number = re.search(
        r"^(?:pages?|página|seite|страница|no\.?|p\.?|页|第)\D{0,5}\d{1,5}",
        compact,
    )
    date = re.search(
        r"(?<!\d)(?:"
        r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}"
        r"|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}"
        r"|\d{4}年\d{1,2}月\d{1,2}日"
        r")(?!\d)",
        compact,
    )
    if page_number is not None and date is not None and page_number.end() <= date.start():
        return True

    # Some extracted footers split date digits into short spaced groups. Keep
    # whitespace here so the page number remains distinct from the following
    # groups; geometry and the page-prefix requirement are enforced by the
    # caller before this predicate is used.
    spaced_page_number = re.match(
        r"^(?:pages?|página|seite|страница|no\.?|p\.?|页|第)\s*\D{0,5}\d{1,5}(?=\s|[-/.]|$)",
        normalized,
    )
    if spaced_page_number is None:
        return False
    suffix = normalized[spaced_page_number.end():]
    groups = re.findall(r"\d+", suffix)
    numeric_suffix = re.sub(
        r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b",
        "",
        suffix,
    )
    return (
        len(groups) >= 4
        and all(1 <= len(group) <= 2 for group in groups)
        and re.fullmatch(r"[\s\d/.-]+", numeric_suffix) is not None
    )


def _separate_illustration_lines(page, body, lines):
    """Keep complete picture readings and replace only duplicate body OCR."""
    if any(row.get("_scan_grid") or row.get("_scan_page") for row in lines):
        return None
    try:
        native = [
            {"text": row["text"], "source_kind": "pdf_native_text", "line_id": f"native-l{i}",
             "bbox": (row["x0"], row["top"], row["x1"], row["bottom"])}
            for i, row in enumerate(page.extract_text_lines(return_chars=False), 1)
        ]
        images = [_image_bbox(image) for image in page.images]
        if not all(images) or "".join(body.split()) != "".join(
            "".join(row["text"].split()) for row in native
        ):
            return None
        if any(_boxes_overlap(row["bbox"], box) for row in native for box in images):
            return None
        pictures = []
        for row in lines:
            box = row.get("bbox")
            if not box:
                return None
            on_body = any(_boxes_overlap(box, line["bbox"]) for line in native)
            if any(_boxes_overlap(box, image) for image in images):
                if on_body or not any(_ocr_center_in_box(box, image) for image in images):
                    return None
                pictures.append(dict(row, source_kind="pdf_ocr_image_region"))
            elif (row.get("review_reason")
                  or not any(_ocr_center_in_box(box, line["bbox"]) for line in native)):
                return None
        if pictures:
            return sorted(native + pictures, key=lambda r: (r["bbox"][1], r["bbox"][0]))
    except (AttributeError, TypeError, ValueError, KeyError, IndexError):
        return None
    return None


def _merge_native_and_ocr_lines(
    *,
    native_lines: Sequence[_PageTextLine],
    ocr_lines: Sequence[Mapping[str, Any]],
    replaced: Sequence[_PageTextLine],
) -> list[dict[str, Any]]:
    """Combine the page's own lines with what OCR recovered for a region.

    Duplicates are dropped (OCR often re-reads a line the text layer already
    provides) and conflicts are resolved in favour of the reliable side: OCR wins
    where the native line was unreadable, the native text wins where it was fine.
    Nothing here is chosen by length.
    """

    replaced_ids = {id(line) for line in replaced}
    merged: list[dict[str, Any]] = []
    for line in native_lines:
        if id(line) in replaced_ids:
            continue
        merged.append(
            {
                "text": line.text,
                "bbox": (line.x0, line.top, line.x1, line.bottom or line.top),
                "source_kind": "pdf_native_text",
            }
        )

    def _same_located_text(record: Mapping[str, Any], candidate: Mapping[str, Any]) -> bool:
        if _compact_ocr_locator_text(record.get("text")) != _compact_ocr_locator_text(
            candidate.get("text")
        ):
            return False
        left, right = record.get("bbox"), candidate.get("bbox")
        return bool(
            isinstance(left, (list, tuple))
            and isinstance(right, (list, tuple))
            and len(left) >= 4
            and len(right) >= 4
            and _boxes_overlap(left, right)
        )

    for record in ocr_lines:
        text = str(record.get("text") or "").strip()
        if not text:
            continue
        if any(_same_located_text(record, existing) for existing in merged):
            # OCR can re-read either a retained native line or overlapping OCR
            # regions; the location check keeps genuine repeated labels.
            continue
        merged.append(dict(record))
    merged.sort(
        key=lambda item: (
            float(item["bbox"][1]) if item.get("bbox") else 0.0,
            float(item["bbox"][0]) if item.get("bbox") else 0.0,
        )
    )
    return merged


def _text_from_merged_lines(
    lines: Sequence[Mapping[str, Any]],
    *,
    column_count_hint: int = 1,
    page_width: float = 0.0,
    page_height: float = 0.0,
) -> str:
    """Join located lines back into page text, keeping paragraph breaks.

    Blank lines are reintroduced where the source had a visible vertical gap, so
    the downstream paragraph splitter still sees the page's paragraph structure.
    """

    if column_count_hint > 1 and page_width > 0.0:
        located: list[_PageTextLine] = []
        for line in lines:
            text = str(line.get("text") or "").strip()
            bbox = line.get("bbox")
            if not text or not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
                continue
            try:
                x0, top, x1, bottom = (float(value) for value in bbox[:4])
            except (TypeError, ValueError):
                continue
            located.append(
                _PageTextLine(text=text, x0=x0, x1=x1, top=top, bottom=bottom)
            )
        if located:
            return _order_page_lines_by_region(
                located, width=page_width, height=page_height
            )

    boxes: list[tuple[float, float]] = []
    for line in lines:
        bbox = line.get("bbox")
        if not bbox or len(bbox) < 4:
            boxes.append((0.0, 0.0))
            continue
        boxes.append((float(bbox[1]), float(bbox[3])))
    heights = [max(1.0, bottom - top) for top, bottom in boxes if bottom > top]
    median_height = sorted(heights)[len(heights) // 2] if heights else 10.0
    parts: list[str] = []
    previous_bottom: float | None = None
    for index, line in enumerate(lines):
        text = str(line.get("text") or "").strip()
        if not text:
            continue
        top, bottom = boxes[index]
        if previous_bottom is not None and top - previous_bottom > median_height * 0.8:
            parts.append("")
        parts.append(text)
        if bottom > top:
            previous_bottom = bottom
    return "\n".join(parts).strip()


def _enhance_page_regions(
    *,
    page: Any,
    engine: Any,
    regions: Sequence[tuple[float, float, float, float]],
    native_lines: Sequence[_PageTextLine],
    target_lines: Sequence[_PageTextLine],
    min_cid_tokens: int,
    min_cid_char_ratio: float,
    resolution: int,
    confidence_threshold: float,
    merge_line_gap_ratio: float,
    timings: _OcrStageTimings,
    image_regions: Sequence[tuple[float, float, float, float]] = (),
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Read each enhancement region and merge it with the page's own lines.

    Text recovered from a picture region is labelled as such: it is a
    transcription of an image, not the page's own text, and a consumer has to be
    able to tell the two apart (and point back at the region it came from).
    """

    merged_records: list[dict[str, Any]] = []
    replaced: list[_PageTextLine] = []
    target_ids = {id(line) for line in target_lines}
    failure: str | None = None
    enhanced = 0
    for region in regions:
        records, error = _extract_ocr_region_lines(
            page,
            engine=engine,
            bbox=region,
            resolution=resolution,
            confidence_threshold=confidence_threshold,
            merge_line_gap_ratio=merge_line_gap_ratio,
            timings=timings,
        )
        if error is not None or not records:
            timings.ocr_region_failures.append(
                {"bbox": list(region), "reason": error or "empty_ocr_text"}
            )
            failure = failure or error
            continue
        from_picture = any(_boxes_overlap(region, image_region) for image_region in image_regions)
        if from_picture:
            records = [
                dict(record, source_kind="pdf_ocr_image_region") for record in records
            ]
        else:
            # A band can straddle good text. A recognized row only provides
            # replacement evidence for the bad line at its own location.
            band = _lines_intersecting(native_lines, region)
            recovered = set()
            located = []
            for record in records:
                if detect_page_garble_reason(
                    record["text"], min_cid_tokens=min_cid_tokens,
                    min_cid_char_ratio=min_cid_char_ratio,
                ) in {"cid_dense", "pdf_name_dense", "control_char_dense", "low_printable_ratio"}:
                    continue
                x0, top, x1, bottom = record["bbox"]
                center = (top + bottom) / 2
                matches = [
                    line for line in band
                    if line.top <= center < line.bottom and x0 < line.x1 and x1 > line.x0
                ]
                if matches and all(id(line) not in target_ids for line in matches):
                    continue
                # OCR can also find text in a gap in the native layer. Keep
                # that text without using it to remove a neighbouring line.
                located.append(record)
                recovered.update(id(line) for line in matches if id(line) in target_ids)
            for line in band:
                if id(line) not in target_ids:
                    continue
                if id(line) in recovered:
                    replaced.append(line)
                else:
                    timings.ocr_region_failures.append({
                        "bbox": [line.x0, line.top, line.x1, line.bottom],
                        "reason": "unrecovered_text",
                    })
            records = located
        if not records:
            continue
        enhanced += 1
        merged_records.extend(records)
    if not merged_records:
        return None, failure
    timings.regions_enhanced = enhanced
    return (
        _merge_native_and_ocr_lines(
            native_lines=native_lines,
            ocr_lines=merged_records,
            replaced=replaced,
        ),
        None,
    )


def _prepare_ocr_input_image(rendered: Any, *, engine: Any) -> Any:
    if getattr(engine, "_parsecore_rapidocr", False):        return rendered.convert("L")
    module_name = getattr(type(engine), "__module__", "")
    if "rapidocr" in module_name.lower():
        return rendered.convert("L")
    return rendered


def _collect_ocr_lines(
    result: Any,
    *,
    confidence_threshold: float,
    column_count_hint: int,
    page_width: float,
) -> list[_OcrLine]:
    lines: list[_OcrLine] = []
    for entry in result or []:
        try:
            box, text, confidence = entry
        except (TypeError, ValueError):
            continue
        if not isinstance(text, str) or not text.strip():
            continue
        try:
            confidence_value = float(confidence)
        except (TypeError, ValueError):
            confidence_value = 0.0
        if confidence_value < confidence_threshold:
            continue
        try:
            xs = [float(point[0]) for point in box]
            ys = [float(point[1]) for point in box]
        except (TypeError, ValueError, IndexError):
            continue
        bbox = (min(xs), min(ys), max(xs), max(ys))
        column_index = 0
        if column_count_hint > 1 and page_width > 0.0:
            column_width = page_width / float(column_count_hint)
            center_x = (bbox[0] + bbox[2]) / 2.0
            column_index = min(
                column_count_hint - 1,
                max(0, int(center_x / max(column_width, 1.0))),
            )
        lines.append(
            _OcrLine(
                bbox=bbox,
                text=text.strip(),
                confidence=confidence_value,
                column_index=column_index,
            )
        )

    lines.sort(key=lambda item: (item.column_index, item.bbox[1], item.bbox[0]))
    return lines


def _order_cell_words(lines: list[_OcrLine]) -> list[_OcrLine]:
    """Restore left-to-right word order inside one horizontal cell crop."""
    if len(lines) < 2 or any(
        unicodedata.bidirectional(ch) in {"R", "AL", "RLO", "RLE", "RLI"}
        for line in lines for ch in line.text
    ):
        return lines
    result = []
    start = 0
    while start < len(lines):
        # Input is top-sorted. Anchor on the first box, so a succession of
        # slightly lower words cannot join the next baseline.
        _, top, _, bottom = lines[start].bbox
        height = bottom - top
        end = start + 1
        while end < len(lines):
            _, y, _, b = lines[end].bbox
            if not (0 < height and 0.5 * height <= b - y <= 2 * height
                    and min(b, bottom) - y >= 0.7 * min(height, b - y)
                    and abs((y + b) - (top + bottom)) <= 0.7 * height):
                break
            end += 1
        row = sorted(lines[start:end], key=lambda item: item.bbox[0])
        # Overprinted or stacked boxes have no unambiguous horizontal order.
        for left, right in zip(row, row[1:]):
            a, b = left.bbox, right.bbox
            width = min(a[2] - a[0], b[2] - b[0])
            if width <= 0 or a[2] - b[0] > 0.25 * width:
                row = lines[start:end]
                break
        result.extend(row)
        start = end
    return result


def _group_ocr_line_groups(
    lines: Sequence[_OcrLine],
    *,
    merge_line_gap_ratio: float,
) -> list[list[_OcrLine]]:
    if not lines:
        return []

    groups: list[list[_OcrLine]] = []
    current: list[_OcrLine] = [lines[0]]
    previous = lines[0]
    for line in lines[1:]:
        previous_height = max(1.0, previous.bbox[3] - previous.bbox[1])
        current_height = max(1.0, line.bbox[3] - line.bbox[1])
        vertical_gap = line.bbox[1] - previous.bbox[3]
        x_shift = abs(line.bbox[0] - previous.bbox[0])
        same_paragraph = (
            line.column_index == previous.column_index
            and 0.0 <= vertical_gap <= max(previous_height, current_height) * merge_line_gap_ratio
            and x_shift <= max(previous_height, current_height) * 6.0
        )
        if same_paragraph:
            current.append(line)
        else:
            groups.append(current)
            current = [line]
        previous = line
    groups.append(current)
    return [group for group in groups if any(item.text.strip() for item in group)]


def _ocr_paragraphs_from_line_groups(
    groups: Sequence[Sequence[_OcrLine]],
) -> list[str]:
    paragraphs = [
        " ".join(line.text for line in group if line.text.strip()).strip()
        for group in groups
    ]
    return [paragraph for paragraph in paragraphs if paragraph.strip()]


def _ocr_line_records(
    groups: Sequence[Sequence[_OcrLine]],
    *,
    rendered_width: float,
    rendered_height: float,
    page_width: float,
    page_height: float,
    origin: tuple[float, float] = (0.0, 0.0),
    source_width: float | None = None,
    source_height: float | None = None,
) -> list[dict[str, Any]]:
    """Map rendered line boxes back to page coordinates.

    ``origin``/``source_width``/``source_height`` describe the region that was
    rendered: OCR that ran on a crop reports boxes relative to that crop, and they
    have to come back as page coordinates for the reader to point at the page.
    """

    if rendered_width <= 0.0 or rendered_height <= 0.0:
        return []
    target_width = page_width if page_width > 0.0 else rendered_width
    target_height = page_height if page_height > 0.0 else rendered_height
    region_width = target_width if source_width is None else float(source_width)
    region_height = target_height if source_height is None else float(source_height)
    scale_x = region_width / rendered_width
    scale_y = region_height / rendered_height
    origin_x, origin_top = float(origin[0]), float(origin[1])
    records: list[dict[str, Any]] = []
    line_number = 1
    for paragraph_index, group in enumerate(groups, start=1):
        for paragraph_line_index, line in enumerate(group, start=1):
            x0, top, x1, bottom = line.bbox
            records.append(
                {
                    "line_id": f"ocr-p{paragraph_index}-l{paragraph_line_index}",
                    "line_index": line_number,
                    "paragraph_index": paragraph_index,
                    "paragraph_line_index": paragraph_line_index,
                    "text": line.text,
                    "bbox": (
                        round(origin_x + x0 * scale_x, 4),
                        round(origin_top + top * scale_y, 4),
                        round(origin_x + x1 * scale_x, 4),
                        round(origin_top + bottom * scale_y, 4),
                    ),
                    "page_width": float(target_width),
                    "page_height": float(target_height),
                    "confidence": round(float(line.confidence), 4),
                    "source_kind": "pdf_ocr_fallback",
                }
            )
            line_number += 1
    return records


def _should_rebuild_multi_column_text(page: Any, *, column_count_hint: int) -> bool:
    if column_count_hint <= 1:
        return False
    try:
        width = float(page.width or 0.0)
        height = float(page.height or 0.0)
        return width > 0.0 and height > 0.0
    except (TypeError, ValueError):
        return False


@dataclass(slots=True, frozen=True)
class _PageTextLine:
    """One visual line of a page, with the geometry needed to place it."""

    text: str
    x0: float
    x1: float
    top: float
    bottom: float = 0.0


def _page_text_lines(page: Any) -> list[_PageTextLine]:
    """Read the page as whole lines.

    Whole lines are the unit that makes a two-column page readable: a line that
    crosses the gutter (a page header, a spanning title, a full-width table row)
    belongs to the page flow, while a line that stays inside one column belongs
    to that column.  Cropping the page into bands instead cuts those lines in
    half, which is how a title ends up as "飞行" plus "行运行手册".

    Lines are grouped from words, not taken from the reader's own line API: that
    API joins two columns that share a baseline into one line ("…requires a" +
    "Remove the retaining ring…"), which hides the gutter and made a genuinely
    two-column page look single-column.  A gap wider than a word space starts a
    new line, so each column keeps its own.
    """

    word_lines = _page_word_lines(page)
    if word_lines:
        return word_lines

    extract = getattr(page, "extract_text_lines", None)
    if not callable(extract):
        return []
    try:
        raw_lines = extract() or []
    except Exception:
        return []
    lines: list[_PageTextLine] = []
    for entry in raw_lines:
        if not isinstance(entry, Mapping):
            continue
        text = str(entry.get("text") or "").strip()
        if not text:
            continue
        try:
            lines.append(
                _PageTextLine(
                    text=text,
                    x0=float(entry["x0"]),
                    x1=float(entry["x1"]),
                    top=float(entry["top"]),
                    bottom=float(entry.get("bottom", entry["top"])),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    lines.sort(key=lambda item: (item.top, item.x0))
    return lines


def _page_word_lines(page: Any) -> list[_PageTextLine]:
    """Group words into lines, splitting wherever the gap is a column gutter."""

    extract_words = getattr(page, "extract_words", None)
    if not callable(extract_words):
        return []
    try:
        words = list(extract_words() or [])
    except Exception:
        return []
    if not words:
        return []
    width = float(getattr(page, "width", 0.0) or 0.0)
    gap_tolerance = max(12.0, width * 0.03) if width > 0.0 else 12.0
    rows: dict[int, list[Mapping[str, Any]]] = {}
    for word in words:
        if not isinstance(word, Mapping) or not str(word.get("text") or "").strip():
            continue
        try:
            top = float(word["top"])
        except (KeyError, TypeError, ValueError):
            continue
        rows.setdefault(round(top / 2.0), []).append(word)
    lines: list[_PageTextLine] = []
    for key in sorted(rows):
        group = sorted(rows[key], key=lambda item: float(item["x0"]))
        current: list[Mapping[str, Any]] = [group[0]]
        for word in group[1:]:
            try:
                gap = float(word["x0"]) - float(current[-1]["x1"])
            except (KeyError, TypeError, ValueError):
                gap = 0.0
            if gap > gap_tolerance:
                lines.append(_line_from_words(current))
                current = [word]
            else:
                current.append(word)
        lines.append(_line_from_words(current))
    return [line for line in lines if line.text]


def _line_from_words(words: Sequence[Mapping[str, Any]]) -> _PageTextLine:
    texts = [str(word.get("text") or "") for word in words]
    try:
        x0 = float(words[0]["x0"])
        x1 = float(words[-1]["x1"])
        top = float(words[0]["top"])
        bottom = float(words[-1].get("bottom", words[-1].get("top", top)))
    except (KeyError, TypeError, ValueError):
        return _PageTextLine(text="", x0=0.0, x1=0.0, top=0.0, bottom=0.0)
    return _PageTextLine(
        text=" ".join(part for part in texts if part).strip(),
        x0=x0,
        x1=x1,
        top=top,
        bottom=max(bottom, top),
    )


def _line_spans_columns(line: _PageTextLine, *, width: float) -> bool:
    """Whether a line crosses the middle of the page instead of a single column."""

    if width <= 0.0:
        return False
    if line.x1 - line.x0 >= width * 0.55:
        return True
    return line.x0 <= width * 0.48 and line.x1 >= width * 0.52


def _line_column(line: _PageTextLine, *, width: float) -> int:
    """Which column a line belongs to (0 = left, 1 = right)."""

    if line.x1 <= width * 0.48:
        return 0
    if line.x0 >= width * 0.52:
        return 1
    return 0 if (line.x0 + line.x1) / 2.0 < width / 2.0 else 1


def _order_page_lines_by_region(
    lines: Sequence[_PageTextLine], *, width: float, height: float = 0.0
) -> str:
    """Order lines by region, then merge the wrapped lines inside each region.

    Content above the first gutter-crossing line is emitted in reading order,
    then each column is read to its end, then the next spanning line, and so on.
    A column is never interleaved with its neighbour, which is what produced the
    stray half-titles and mis-ordered rows of the previous band crop.

    Inside a region the visual lines are one paragraph's worth of text, not
    separate paragraphs: they are joined like the running text they are.  A line
    that is its own region type -- a figure/table caption, a footnote -- always
    starts its own block, so a caption between two paragraphs is not swallowed by
    either.
    """

    blocks: list[str] = []
    column_lines: list[list[_PageTextLine]] = [[], []]

    def _flush_region(buffer: Sequence[_PageTextLine]) -> None:
        # A region is one block, and the wrapped lines inside it are one paragraph:
        # joining them is what turns a column of visual lines back into running
        # text.  A caption or a footnote ends the block it interrupts, so it is
        # never read as part of the paragraph around it.
        region_lines: list[str] = []

        def _flush_lines() -> None:
            if region_lines:
                blocks.append("\n".join(region_lines))
                region_lines.clear()

        paragraph = ""
        for line in buffer:
            if _page_line_kind(line, height=height) != _PAGE_LINE_BODY:
                if paragraph:
                    region_lines.append(paragraph)
                    paragraph = ""
                _flush_lines()
                blocks.append(line.text)
                continue
            if paragraph and _joins_into_paragraph(paragraph, line.text):
                paragraph = _merge_wrapped_lines(paragraph, line.text)
                continue
            if paragraph:
                region_lines.append(paragraph)
            paragraph = line.text
        if paragraph:
            region_lines.append(paragraph)
        _flush_lines()

    def _flush_columns() -> None:
        for buffer in column_lines:
            if buffer:
                _flush_region(buffer)
                buffer.clear()

    for line in lines:
        if _line_spans_columns(line, width=width):
            _flush_columns()
            blocks.append(line.text)
            continue
        column_lines[_line_column(line, width=width)].append(line)
    _flush_columns()
    return "\n\n".join(block for block in blocks if block.strip())


#: Line kinds a region can hold.  Only body lines are merged into paragraphs.
_PAGE_LINE_BODY = "body"
_PAGE_LINE_CAPTION = "caption"
_PAGE_LINE_FOOTNOTE = "footnote"

#: A figure/table caption: "图 1", "表 2-1", "Figure 3", "Table 4".
_PAGE_CAPTION_PATTERN = re.compile(
    r"^\s*(?:图|表|附图|附表|Figure|Fig\.?|Table|Tab\.?)"
    r"\s*[0-9一二三四五六七八九十]{1,4}(?:\s*[-–—.．]\s*[0-9一二三四五六七八九十]{1,4})?"
    r"\s*(?:[:：.、]|\s|$)",
    re.IGNORECASE,
)
#: A footnote line: it starts with a note marker.
_PAGE_FOOTNOTE_PATTERN = re.compile(
    r"^\s*(?:[*†‡§]|注\s*[:：]|Notes?\s*[:：]|Sources?\s*[:：]"
    r"|[0-9]{1,2}\s*[.)、]|[（(][0-9]{1,2}[)）]|[a-z]\s*[.)])\s*\S"
)
#: A line that opens a new item instead of continuing the previous one.
_PAGE_LIST_ITEM_PATTERN = re.compile(
    r"^\s*(?:[（(]?[0-9]{1,3}[)）.、]|[•·▪◦※]|[-–—]\s|[（(][一二三四五六七八九十]{1,3}[)）])"
)
_PAGE_SENTENCE_END = "。．.！!？?；;：:…"
#: Below this length a line is a label or a table value, not a wrapped sentence.
_PAGE_MERGE_MIN_CHARS = 10
_CJK_PATTERN = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")


def _page_line_kind(line: _PageTextLine, *, height: float) -> str:
    """What a visual line is: body text, a caption, or a footnote.

    The distinction is what keeps a caption from being merged into the paragraph
    above it.  A footnote needs both cues -- a note marker and the bottom band of
    the page -- because numbered body lines exist in the middle of a page too.
    """

    text = str(line.text or "").strip()
    if not text:
        return _PAGE_LINE_BODY
    if _PAGE_CAPTION_PATTERN.match(text):
        return _PAGE_LINE_CAPTION
    if height > 0.0 and line.top >= height * 0.9 and _PAGE_FOOTNOTE_PATTERN.match(text):
        return _PAGE_LINE_FOOTNOTE
    return _PAGE_LINE_BODY


def _joins_into_paragraph(previous: str, current: str) -> bool:
    """Whether ``current`` continues the paragraph ``previous`` belongs to."""

    left = str(previous or "").strip()
    right = str(current or "").strip()
    if not left or not right:
        return False
    # A short line is a label, a heading or a table value: it does not continue a
    # wrapped sentence, and a wrapped sentence is never that short.
    if len(left) < _PAGE_MERGE_MIN_CHARS:
        return False
    if left.endswith(tuple(_PAGE_SENTENCE_END)):
        return False
    if _PAGE_LIST_ITEM_PATTERN.match(right):
        return False
    return True


def _merge_wrapped_lines(previous: str, current: str) -> str:
    """Join two lines of one paragraph the way the source reads them.

    Chinese text continues without a space; Latin text needs one.  A hyphen at the
    end of a line that split a word is dropped, which is what the reader does.
    """

    left = str(previous or "").rstrip()
    right = str(current or "").lstrip()
    if not left:
        return right
    if not right:
        return left
    if left.endswith("-") and right[:1].islower():
        return left[:-1] + right
    if _CJK_PATTERN.match(left[-1]) and _CJK_PATTERN.match(right[0]):
        return left + right
    return f"{left} {right}"


def _extract_text_by_columns(
    page: Any,
    bboxes: Sequence[tuple[float, float, float, float]],
    *,
    column_count: int,
) -> str:
    """Extract text region-by-region to preserve multi-column reading order.

    Used only for pages already flagged as likely multi-column.  Lines are placed
    by the region they belong to (page flow / left column / right column) instead
    of being cut out of a fixed band, so a spanning title, a repeating header row
    or a full-width table row stays whole and keeps its position.
    """

    filtered = _filter_page_excluding_bboxes(page, bboxes)
    if column_count <= 1:
        return _extract_text_excluding_bboxes(page, bboxes) if bboxes else (page.extract_text() or "")

    width = float(getattr(filtered, "width", 0.0) or 0.0)
    if width <= 0.0:
        return filtered.extract_text() or ""

    lines = _page_text_lines(filtered)
    if not lines:
        return filtered.extract_text() or ""
    ordered = _order_page_lines_by_region(
        lines, width=width, height=float(getattr(filtered, "height", 0.0) or 0.0)
    )
    return ordered or (filtered.extract_text() or "")


def _estimate_column_count(
    page: Any,
    *,
    words: Sequence[Mapping[str, Any]] | None = None,
) -> int:
    """Detect a repeated central gutter before merging words into wide lines.

    Aligned left/right Chinese columns share the same y position; merging them
    first incorrectly treated every row as a single wide line.
    """

    if words is None:
        try:
            words = page.extract_words() or []
        except Exception:
            return 1

    height = float(page.height or 0.0)
    width = float(page.width or 0.0)
    if width <= 0.0 or height <= 0.0:
        return 1

    rows: dict[int, list[tuple[float, float]]] = {}
    for word in words:
        try:
            if not str(word.get("text") or "").strip():
                continue
            x0, x1, top = float(word["x0"]), float(word["x1"]), float(word["top"])
            rows.setdefault(round(top / 3.0), []).append((x0, x1))
        except (KeyError, TypeError, ValueError):
            continue
    gutter_bands: set[int] = set()
    gutter_rows = 0
    for row, spans in rows.items():
        spans.sort()
        for left, right in zip(spans, spans[1:]):
            if (left[1] <= width * 0.52 and right[0] >= width * 0.48
                    and right[0] - left[1] >= width * 0.035
                    and left[1] - spans[0][0] >= width * 0.18
                    and spans[-1][1] - right[0] >= width * 0.18):
                gutter_rows += 1
                gutter_bands.add(int((row * 3.0 / height) * 20))
                break
    if gutter_rows >= 8 and len(gutter_bands) >= 6:
        return 2

    lines: list[dict[str, float | int]] = []
    for word in words:
        text = str(word.get("text") or "").strip()
        if not text:
            continue
        try:
            x0 = float(word.get("x0", 0.0))
            x1 = float(word.get("x1", x0))
            top = float(word.get("top", 0.0))
        except (TypeError, ValueError):
            continue
        if not lines or abs(top - float(lines[-1]["top"])) > 3.0:
            lines.append({"top": top, "x0": x0, "x1": x1, "words": 1})
            continue
        lines[-1]["x0"] = min(float(lines[-1]["x0"]), x0)
        lines[-1]["x1"] = max(float(lines[-1]["x1"]), x1)
        lines[-1]["words"] = int(lines[-1]["words"]) + 1

    if len(lines) < 12:
        return 1

    left_bands: set[int] = set()
    right_bands: set[int] = set()
    wide_lines = 0
    for line in lines:
        x0 = float(line["x0"])
        x1 = float(line["x1"])
        span = x1 - x0
        top = float(line["top"])
        band = min(19, max(0, int((top / height) * 20)))
        if span >= width * 0.55:
            wide_lines += 1
            continue
        if int(line["words"]) < 2 or span > width * 0.42:
            continue
        if x1 <= width * 0.48:
            left_bands.add(band)
            continue
        if x0 >= width * 0.52:
            right_bands.add(band)

    shared_bands = left_bands & right_bands
    if (
        len(shared_bands) >= 4
        and len(left_bands) >= 6
        and len(right_bands) >= 6
        and wide_lines <= max(3, len(lines) // 4)
    ):
        return 2
    return 1


def _extract_text_excluding_bboxes(
    page: Any,
    bboxes: Sequence[tuple[float, float, float, float]],
) -> str:
    """Return ``page.extract_text()`` with words inside ``bboxes`` removed.

    pdfplumber's ``filter`` API operates per-object so we drop chars whose
    centre falls inside any table bbox before re-extracting text. Works
    regardless of pdfplumber minor version because it uses the public
    ``page.filter`` callable.
    """

    filtered = _filter_page_excluding_bboxes(page, bboxes)
    return filtered.extract_text() or ""


def _filter_page_excluding_bboxes(
    page: Any,
    bboxes: Sequence[tuple[float, float, float, float]],
) -> Any:
    def _keep(obj: Mapping[str, Any]) -> bool:
        x0 = float(obj.get("x0", 0.0))
        x1 = float(obj.get("x1", 0.0))
        top = float(obj.get("top", 0.0))
        bottom = float(obj.get("bottom", 0.0))
        cx = (x0 + x1) / 2.0
        cy = (top + bottom) / 2.0
        for bx0, btop, bx1, bbottom in bboxes:
            if bx0 <= cx <= bx1 and btop <= cy <= bbottom:
                return False
        return True

    return page.filter(_keep)


# --- A4 hookup helpers --------------------------------------------------------


_LLM_REFINE_KEYWORD_PATTERN = re.compile(
    r"\b(?:NOTE|WARNING|CAUTION|SB|Service\s+Bulletin|Step|Procedure)\b",
    re.IGNORECASE,
)


def _is_low_confidence_paragraph(
    paragraph: str,
    *,
    min_length: int,
    min_markers: int,
) -> bool:
    """Conservative gate for sending a paragraph to the LLM refiner.

    Triggers only when the paragraph is long, contains multiple structural
    markers, AND mentions a procedural keyword. This intentionally biases
    towards skipping borderline cases so the per-document call cap is spent
    on the highest-value candidates.
    """

    if len(paragraph) < min_length:
        return False
    structural_markers = sum(
        1
        for pattern in _STRUCTURAL_ITEM_PATTERNS
        for _ in pattern.finditer(paragraph)
    )
    structural_markers += len(
        re.findall(r"(?:^|\s)(?:\(\d+\)|\([A-Za-z]\))", paragraph)
    )
    if structural_markers < min_markers:
        return False
    if not _LLM_REFINE_KEYWORD_PATTERN.search(paragraph):
        return False
    return True


def _refine_with_semantic_similarity(
    paragraphs: list[str],
    *,
    refiner: Any,
    merge_threshold: float,
    split_threshold: float,
) -> list[str]:
    """Apply host-injected vector similarity to merge adjacent paragraphs.

    The host-supplied refiner exposes ``similarity(left, right) -> float``.
    When two adjacent paragraphs score above ``merge_threshold`` and the join
    would not exceed a hard length cap, they are merged.  Below
    ``split_threshold`` the paragraphs are kept separate (default behaviour).

    Any exception raised by the host refiner is swallowed to preserve the
    parse pipeline; ParseCore never owns the model lifecycle.
    """

    if not paragraphs or len(paragraphs) < 2:
        return paragraphs
    similarity = getattr(refiner, "similarity", None)
    if not callable(similarity):
        return paragraphs
    merged: list[str] = [paragraphs[0]]
    for current in paragraphs[1:]:
        previous = merged[-1]
        # Skip very short fragments and tabular markers; merging those would
        # create false joins.
        if len(previous) + len(current) > 4000:
            merged.append(current)
            continue
        try:
            score = float(similarity(left=previous, right=current))
        except Exception:
            merged.append(current)
            continue
        if score >= merge_threshold:
            merged[-1] = previous.rstrip() + "\n" + current.lstrip()
        else:
            merged.append(current)
    return merged


def _refine_low_confidence_paragraphs(
    paragraphs: list[str],
    *,
    refiner: Any,
    min_length: int,
    min_markers: int,
) -> list[str]:
    if not paragraphs:
        return paragraphs
    refine = getattr(refiner, "refine_paragraph", None)
    if not callable(refine):
        return paragraphs
    refined: list[str] = []
    for paragraph in paragraphs:
        if not _is_low_confidence_paragraph(
            paragraph, min_length=min_length, min_markers=min_markers
        ):
            refined.append(paragraph)
            continue
        try:
            parts = refine(paragraph)
        except Exception:
            refined.append(paragraph)
            continue
        if not parts:
            refined.append(paragraph)
            continue
        refined.extend(parts)
    return refined


def build_parser(
    name: str,
    *,
    media_types: Sequence[str],
    extensions: Sequence[str],
    options: Mapping[str, Any] | None = None,
    ocr_provider_settings: OcrProviderSettings | None = None,
    boundary_refiner: Any = None,
    semantic_refiner: Any = None,
) -> ParserAdapter:
    normalized = name.strip().lower()
    if normalized == "docx-native":
        return DocxParser(media_types=media_types, extensions=extensions)
    if normalized == "excel-native":
        return ExcelParser(media_types=media_types, extensions=extensions, options=options)
    if normalized == "text-native":
        return TextParser(media_types=media_types, extensions=extensions)
    if normalized in ("docling-local", "docling"):
        return DoclingParser(
            media_types=media_types,
            extensions=extensions,
            options=options,
        )
    if normalized == "pdf-text":
        return PdfTextParser(
            media_types=media_types,
            extensions=extensions,
            options=options,
            ocr_provider_settings=ocr_provider_settings,
            boundary_refiner=boundary_refiner,
            semantic_refiner=semantic_refiner,
        )
    if normalized in ("pymupdf4llm-local", "pymupdf4llm"):
        return PyMuPdf4LlmParser(
            media_types=media_types,
            extensions=extensions,
            options=options,
        )
    if normalized in ("image-ocr", "ocr"):
        return ImageOcrParser(
            media_types=media_types,
            extensions=extensions,
            options=options,
            ocr_provider_settings=ocr_provider_settings,
        )
    raise KeyError(
        f"unknown parser implementation {name!r}; known implementations: "
        + ", ".join(known_parser_names())
    )


def build_parser_or_placeholder(
    name: str,
    *,
    media_types: Sequence[str],
    extensions: Sequence[str],
    options: Mapping[str, Any] | None = None,
    ocr_provider_settings: OcrProviderSettings | None = None,
    boundary_refiner: Any = None,
    semantic_refiner: Any = None,
) -> ParserAdapter:
    """Build a real parser, or an explicit placeholder when the name is unknown.

    P0-01 keeps :func:`build_parser` strict.  Callers that have an explicit,
    operator-visible opt-in (``project.allow_placeholder_parsers``) use this
    entry point instead; the returned :class:`~parsecore.stubs.StubParser`
    advertises ``is_placeholder`` so the runtime can flag the result.
    """

    try:
        return build_parser(
            name,
            media_types=media_types,
            extensions=extensions,
            options=options,
            ocr_provider_settings=ocr_provider_settings,
            boundary_refiner=boundary_refiner,
            semantic_refiner=semantic_refiner,
        )
    except KeyError:
        from .stubs import StubParser

        return StubParser(name=name, media_types=media_types, extensions=extensions)

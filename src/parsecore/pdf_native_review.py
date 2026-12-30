"""Cross-check native table text against PDF clipping, without OCR or new cells."""

from collections import Counter
from contextlib import contextmanager
from itertools import groupby
import logging
import unicodedata

_LOGGER = logging.getLogger(__name__)


@contextmanager
def native_review_document(file_path):
    """Share the optional PDF reader within one layout pass."""
    try:
        import pymupdf as pdf

        document = pdf.open(file_path)
    except ImportError:
        yield None
        return
    except Exception as exc:
        _LOGGER.warning("Native table comparison unavailable (%s)", type(exc).__name__)
        yield None
        return
    with document:
        yield document


def _glyphs(page, flags):
    # Ignore accessibility replacements in both passes: ActualText can differ
    # from the painted digits, which a clipping fix must never reinterpret.
    result = []
    for block in page.get_text("rawdict", flags=flags)["blocks"]:
        for line in block.get("lines", ()):
            if tuple(line["dir"]) != (1, 0):
                return None
            for span in line["spans"]:
                for char in span["chars"]:
                    x0, top, x1, bottom = char["bbox"]
                    result.append(dict(
                        text=char["c"], x0=x0, x1=x1, top=top, bottom=bottom,
                        doctop=top, upright=True, size=span["size"], origin=char["origin"],
                    ))
    return result


def _inside(chars, box):
    x0, top, x1, bottom = box
    return [
        c for c in chars
        if x0 <= (c["x0"] + c["x1"]) / 2 < x1
        and top <= (c["top"] + c["bottom"]) / 2 < bottom
    ]


def _compact(text):
    return "".join(text.split())


def _identity(chars):
    return Counter((tuple(c["origin"]), c["text"]) for c in chars if c["text"].strip())


def _leader(text):
    # A repeated punctuation leader may be advanced at different widths by
    # different readers. Do not generalize this to digits, letters or symbols.
    return {c for c, group in groupby(text)
            if unicodedata.category(c) == "Po" and len(list(group)) >= 8}


def _leader_drift(native, original, native_chars, inside):
    if native == original:
        return False
    leaders = _leader(native) | _leader(original)
    if len(leaders) != 1:
        return False
    leader = leaders.pop()
    if native.replace(leader, "") != original.replace(leader, ""):
        return False
    # Never move decimal punctuation inside a numeric token.
    for text in (native, original):
        if any(c == leader and text[i - 1].isdigit() and text[i + 1].isdigit()
               for i, c in enumerate(text[1:-1], start=1)):
            return False
    # Several consecutive characters overlap by at least a quarter of
    # their width. A difference of punctuation alone is insufficient.
    for chars in (native_chars, inside):
        marks = sorted((c["top"], c["x0"], c["x1"]) for c in chars if c["text"] == leader)
        run = 0
        for (y, x, end), (top, start, _) in zip(marks, marks[1:]):
            run = run + 1 if abs(top - y) < .1 and 0 < start - x < .75 * (end - x) else 0
            if run >= 4:
                return True
    return False


def _compare(boxes, cells, full, visible, native_chars):
    from pdfplumber.utils import extract_text

    candidates = []
    for i, row in enumerate(boxes):
        for j, box in enumerate(row):
            if box is None:
                continue
            inside = _inside(full, box)
            retained = _inside(visible, box)
            before, after = _identity(inside), _identity(retained)
            if not after <= before:
                continue
            text = extract_text(retained)
            native = _compact(cells[i][j] or "")
            if native == _compact(text):
                continue
            original = _compact(extract_text(inside))
            combined = native + original + text
            if "(cid:" in combined or any(
                unicodedata.category(c) == "Co" or c == "\ufffd" for c in combined
            ):
                continue
            if after < before and native == original:
                status = "clip_applied"
            elif _leader_drift(native, original, _inside(native_chars, box), inside):
                status = "leader_repositioned"
            elif after < before:
                status = "needs_review"
            else:
                continue
            candidates.append((i, j, text, status))

    notes = []
    for i, j, text, status in candidates:
        if status != "needs_review":
            cells[i][j] = text
        notes.append({"row_index": i, "col_index": j, "status": status})
    return notes


def review_native_cells(document, page, boxes, cells):
    """Change only existing aligned cells, and only on proven clipping differences."""
    if document is None or not cells:
        return []
    try:
        import pymupdf as pdf

        source = document[page.page_number - 1]
        if (source.rotation or source.first_widget or source.first_annot
                or tuple(page.bbox[:2]) != (0, 0)
                or abs(source.rect.width - page.width) > .01
                or abs(source.rect.height - page.height) > .01):
            return []
        flags = (pdf.TEXTFLAGS_RAWDICT | pdf.TEXT_IGNORE_ACTUALTEXT) & ~pdf.TEXT_PRESERVE_IMAGES
        full = _glyphs(source, flags & ~pdf.TEXT_CLIP)
        visible = _glyphs(source, flags | pdf.TEXT_CLIP)
        if not full or visible is None or not _identity(visible) < _identity(full):
            return []
        return _compare(boxes, cells, full, visible, page.chars)
    except Exception as exc:
        _LOGGER.warning("Native table comparison skipped on page %s (%s)",
                        page.page_number, type(exc).__name__)
        return []

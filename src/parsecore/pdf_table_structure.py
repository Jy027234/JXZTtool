"""Recognize text-line backgrounds misread as a native PDF table."""

from collections.abc import Sequence
from typing import Any


def is_indented_prose(
    page: Any, boxes: Sequence[Sequence[Any]], cells: Sequence[Sequence[str | None]]
) -> bool:
    """Only discard a phantom second column created by white line backgrounds.

    pdfplumber treats even fill-only rectangles as ruling lines. An indent
    creates a second x origin, hence a second column, despite there being no
    adjacent cells. Keep the table if a visible rule or a real grid is possible.
    """
    if len(boxes) < 3 or len(boxes) != len(cells):
        return False
    lines = []
    for row, values in zip(boxes, cells):
        if len(row) != 2 or len(values) != 2 or sum(box is not None for box in row) != 1:
            return False
        col = int(row[0] is None)
        text = values[col] or ""
        if not text.strip() or len(text.splitlines()) != 1 or values[1 - col]:
            return False
        lines.append(row[col])

    left = min(b[0] for b in lines)
    right = lines[0][2]
    if len({b[0] for b in lines}) != 2 or any(
        b[2] != right or b[0] >= (left + right) / 2 for b in lines
    ):
        return False
    if any(abs(a[3] - b[1]) > 1 for a, b in zip(lines, lines[1:])):
        return False

    top, bottom = lines[0][1], lines[-1][3]
    # Even a separate stroke drawn on top of the fill is a real border.
    edges = getattr(page, "edges", ())
    if not edges:
        return False
    for edge in edges:
        if (
            edge["x1"] < left or edge["x0"] > right
            or edge["bottom"] < top or edge["top"] > bottom
        ):
            continue
        if (
            edge.get("object_type") != "rect_edge"
            or edge.get("stroke") is not False
            or not edge.get("fill")
            or edge.get("non_stroking_color") not in (1, (1,), (1, 1, 1), (0, 0, 0, 0))
        ):
            return False
    # pdfplumber snaps nearby edges together, so allow a sub-point shift.
    return all(
        any(
            all(abs(rect[key] - v) < 0.5 for key, v in zip(("x0", "top", "x1", "bottom"), box))
            for rect in getattr(page, "rects", ())
        )
        for box in lines
    )


def reconcile_prose(rows, lines, failures):
    """Keep native text for a one-to-one OCR match, retaining any disagreement."""
    changed = False
    for box, native in rows:
        left, top, right, bottom = box
        matches = []
        for line in lines:
            bounds = line.get("bbox")
            if not bounds or len(bounds) != 4:
                continue
            x0, y0, x1, y1 = bounds
            if left <= (x0 + x1) / 2 < right and top <= (y0 + y1) / 2 < bottom:
                matches.append(line)
        if len(matches) != 1:
            failures.append({"bbox": list(box), "reason": "prose_alignment_uncertain"})
            continue
        line = matches[0]
        observed = line.get("text", "")
        if "".join(observed.split()) == "".join(native.split()):
            continue
        if line.get("review_candidate"):
            line["secondary_candidate"] = line["review_candidate"]
        # Confidence belongs to the competing OCR reading, not the native text.
        if "confidence" in line:
            line["candidate_confidence"] = line.pop("confidence")
        line.update(text=native, source_kind="pdf_native_text", bbox=list(box),
                    review_candidate=observed, review_reason="native_ocr_conflict")
        changed = True
    return changed

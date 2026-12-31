"""Second look at local table crops when the text detector found no value."""

from math import isfinite


def inspect_cell(image, recognize, threshold):
    """Return visual evidence and an optional candidate, never a signed-off value.

    Only remove continuous border strokes near the outside. A minus sign, a
    decimal point or a rule crossing the interior must not become a blank.
    """
    import numpy as np

    pixels = np.asarray(image.convert("RGB"))
    h, w = pixels.shape[:2]
    if min(h, w) < 24:
        return {"status": "insufficient_resolution"}
    ink = pixels.min(axis=2) < 255
    for axis in (0, 1):
        coverage = ink.mean(axis=axis)
        band = min(10, len(coverage) // 6)
        for edge in (range(band), range(len(coverage) - 1, len(coverage) - band - 1, -1)):
            for i in edge:
                if coverage[i] == 0:
                    continue
                if coverage[i] < 0.9:
                    break
                if axis == 0:
                    ink[:, i] = False
                else:
                    ink[i, :] = False
    y, x = np.nonzero(ink)
    if not len(x):
        return {"status": "visually_empty"}
    # A displaced vertical ruling can run through the crop, leaving a tall
    # rectangle after edge removal. Pixels alone cannot distinguish it from
    # a glyph. Require a second render and the actual cross-row vector below.
    start, stop = int(x.min()), int(x.max()) + 1
    if (h >= 48 and stop - start <= min(14, h // 6)
            and min(start, w - stop) + stop - start <= w * 0.15
            and ink[6:-6, start:stop].all()):
        return {"status": "possible_grid_rule", "strip": [start / w, stop / w]}
    if recognize is None:
        return {"status": "ink_present"}
    if x.min() == 0 or x.max() == w - 1 or y.min() == 0 or y.max() == h - 1:
        return {"status": "edge_or_rule"}
    crop = pixels[y.min():y.max() + 1, x.min():x.max() + 1]
    height, width = crop.shape[:2]
    if height > 5 * width or height > 200 or width > 1800 or height < 10:
        return {"status": "complex_ink"}
    # Small isolated glyphs frequently fail detection. Bypass detection only
    # for these bounded crops and keep the recognizer's original orientation.
    images = [
        np.pad(crop, ((4, 4), (margin, margin), (0, 0)), constant_values=255)
        for margin in (3, 7, 11)
    ]
    if width <= 1.25 * height:
        images += [np.tile(part, (1, count, 1)) for count in (3, 5) for part in images[:3]]
    results, _ = recognize(images)
    votes = {}
    for index, (text, score) in enumerate(results):
        text = text.strip()
        score = float(score)
        if not text or not isfinite(score) or not max(0.6, threshold) <= score <= 1.0:
            continue
        if index >= 3:
            repeats = 3 if index < 6 else 5
            # A repeated view supports one isolated glyph, never a sequence.
            if len(text) != repeats or len(set(text)) != 1:
                continue
            text = text[0]
        votes.setdefault(text, []).append(score)
    if len(votes) == 1:
        candidate, scores = next(iter(votes.items()))
        if len(scores) >= 2:
            return {"status": "candidate", "candidate": candidate, "confidence": round(min(scores), 4)}
    return {"status": "conflict" if len(votes) > 1 else "insufficient_confidence"}


def _proven_grid_rule(source, box, strips, drawings, glyphs):
    """Both observed strips must agree with a filled rule spanning multiple rows."""
    import pymupdf as pdf

    rect = pdf.Rect(box)
    if source.get_images() or any(rect.intersects(g) for g in glyphs):
        return False
    found = 0
    for path in drawings:
        r = path["rect"]
        if not r.intersects(rect):
            continue
        if (path["type"] != "f" or len(path["items"]) != 1
                or path["items"][0][0] != "re"):
            return False
        if (r.height <= 2.5 and r.width >= rect.width - 6
                and min(abs((r.y0 + r.y1) / 2 - y) for y in (rect.y0, rect.y1)) <= 1):
            continue
        if r.width > 2.5 or r.y0 > rect.y0 + 1 or r.y1 < rect.y1 - 1:
            return False
        if min(abs((r.x0 + r.x1) / 2 - x) for x in (rect.x0, rect.x1)) <= 1:
            continue
        if r.height < 2 * rect.height:
            return False
        for strip in strips:
            if any(abs(rect.x0 + rel * rect.width - x) > 0.45
                   for rel, x in zip(strip, (r.x0, r.x1))):
                return False
        found += 1
    return found == 1


def verify_visual_blanks(document, page, table):
    """Keep a blank only when both renderers show an empty ruled cell."""
    possible = [x for x in table.unresolved_cells if x.get("status") == "possible_grid_rule"]
    if not table.visual_blanks and not possible:
        return
    source = None
    if document is not None:
        try:
            candidate = document[page.page_number - 1]
            if (not candidate.rotation and abs(candidate.rect.width - page.width) < .01
                    and abs(candidate.rect.height - page.height) < .01):
                source = candidate
        except Exception:
            source = None
    accepted = []
    drawings = glyphs = None
    for item in [*table.visual_blanks, *possible]:
        status = "secondary_render_unavailable"
        if source is not None:
            try:
                from PIL import Image

                pix = source.get_pixmap(clip=item["bbox"], dpi=360, alpha=False)
                image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                second = inspect_cell(image, None, 0)
                status = second["status"]
                if item.get("status") == "possible_grid_rule" and status == "possible_grid_rule":
                    if drawings is None:
                        drawings = source.get_drawings()
                        glyphs = [c[3] for trace in source.get_texttrace() for c in trace["chars"] if c[0] != 32]
                    if _proven_grid_rule(source, item["bbox"], (item["strip"], second["strip"]), drawings, glyphs):
                        accepted.append(dict(item, status="visually_empty", independent_render=True,
                                             blank_basis="cross_row_vector_rule"))
                        table.unresolved_cells.remove(item)
            except Exception:
                status = "secondary_render_failed"
        if item.get("status") == "possible_grid_rule":
            continue
        if status == "visually_empty":
            accepted.append(dict(item, independent_render=True))
        else:
            table.unresolved_cells.append(dict(item, status=status))
    table.visual_blanks = accepted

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


def _has_cell_reading(item):
    return (item.get("candidate") or item.get("secondary_candidate")
            or item.get("cell_evidence") == "secondary_conflict")


def verify_visual_blanks(document, page, table):
    """Keep a blank only when both renderers show an empty ruled cell."""
    possible = [x for x in table.unresolved_cells if x.get("status") == "possible_grid_rule"]
    edges = [x for x in table.unresolved_cells
             if x.get("status") in {"edge_or_rule", "complex_ink", "insufficient_confidence"}
             and x.get("reason") == "empty_ocr_text" and not _has_cell_reading(x)]
    if not table.visual_blanks and not possible and not edges:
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
    drawings = glyphs = primary = None
    for item in [*table.visual_blanks, *possible, *edges]:
        status = "secondary_render_unavailable"
        if source is not None:
            try:
                from PIL import Image

                pix = source.get_pixmap(clip=item["bbox"], dpi=360, alpha=False)
                image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                second = inspect_cell(image, None, 0)
                status = second["status"]
                if (status == "ink_present" and item.get("status") != "possible_grid_rule"
                        and item.get("reason") == "empty_ocr_text" and not _has_cell_reading(item)):
                    profile = _edge_profile(image)
                    if profile and page.width * page.height * 25 <= 16_000_000:
                        if primary is None:
                            primary = page.to_image(resolution=360).original
                        sx, sy = primary.width / page.width, primary.height / page.height
                        l, t, r, b = item["bbox"]
                        first = _edge_profile(primary.crop((
                            round(l * sx), round(t * sy), round(r * sx), round(b * sy)
                        )))
                        if first:
                            if drawings is None:
                                drawings = source.get_drawings()
                                glyphs = [c[3] for tr in source.get_texttrace() for c in tr["chars"] if c[0] != 32]
                            if _seamed_frame(source, item["bbox"], (first, profile), drawings, glyphs):
                                accepted.append(dict(item, status="visually_empty", independent_render=True,
                                                     blank_basis="seamed_vector_frame"))
                                if item in edges:
                                    table.unresolved_cells.remove(item)
                                continue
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
        if item.get("status") == "possible_grid_rule" or item in edges:
            continue
        if status == "visually_empty":
            accepted.append(dict(item, independent_render=True))
        else:
            table.unresolved_cells.append(dict(item, status=status))
    table.visual_blanks = accepted


def _edge_profile(image):
    """Describe a rectangular frame, allowing one step at an image seam."""
    import numpy as np

    mask = np.asarray(image.convert("RGB")).min(axis=2) < 255
    if min(mask.shape) < 60:
        return None
    frame = np.zeros_like(mask)
    sides = []
    # Reconstruct every pixel, including corners. No noise threshold: an
    # isolated dot even next to the border must survive the comparison.
    for a, b in ((mask, frame), (mask[::-1], frame[::-1]),
                 (mask.T, frame.T), (mask.T[::-1], frame.T[::-1])):
        depth = a[:6, 6:-6].sum(axis=0)
        changes = np.flatnonzero(np.diff(depth))
        if len(changes) > 1:
            return None
        seam = None
        if len(changes):
            j = int(changes[0]) + 1
            thicker = j if depth[0] > depth[-1] else len(depth) - j
            if thicker < .75 * len(depth):
                return None
            seam = (6 + j) / a.shape[1]
        depths = np.pad(depth, 6, mode="edge")
        b[:6] |= np.arange(6)[:, None] < depths
        sides.append((int(depth.max()), seam))
    if not np.array_equal(frame, mask) or sum(bool(d) for d, _ in sides) < 3:
        return None
    return sides


def _seamed_frame(source, box, profiles, drawings, glyphs):
    """Prove the entire ink is a ruled frame interrupted by a raster seam."""
    import pymupdf as pdf

    rect = pdf.Rect(box)
    if any(rect.intersects(g) for g in glyphs):
        return False
    images = [pdf.Rect(i["bbox"]) for i in source.get_image_info() if rect.intersects(i["bbox"])]
    if not images or any(i.height < rect.height or i.width < rect.width for i in images):
        return False
    rules = set()
    for path in drawings:
        r = path["rect"]
        if not rect.intersects(r):
            continue
        if path["type"] != "f" or len(path["items"]) != 1 or path["items"][0][0] != "re":
            return False
        if r.width >= rect.width and 0 < r.height <= 2:
            center, edges, base = (r.y0 + r.y1) / 2, (rect.y0, rect.y1), 0
        elif r.height >= rect.height and 0 < r.width <= 2:
            center, edges, base = (r.x0 + r.x1) / 2, (rect.x0, rect.x1), 2
        else:
            return False
        side = min(range(2), key=lambda j: abs(center - edges[j]))
        if abs(center - edges[side]) > .6:
            return False
        rules.add(base + side)
    saw_seam = False
    for profile in profiles:
        if {i for i, (depth, _) in enumerate(profile) if depth} != rules:
            return False
        for side, (_, seam) in enumerate(profile):
            if seam is None:
                continue
            saw_seam = True
            x_edge = side < 2
            pos = rect.x0 + seam * rect.width if x_edge else rect.y0 + seam * rect.height
            if not any(abs(pos - edge) <= .5 for i in images
                       for edge in ((i.x0, i.x1) if x_edge else (i.y0, i.y1))):
                return False
    return saw_seam


def _numeric_span(source, box, pdf):
    """Find a single horizontal painted run. Ignore unreliable Unicode on CID fonts."""
    if (not source.rect.contains(box) or source.first_widget or source.first_annot
            or not 6 <= box.height <= 60 or not box.height <= box.width <= 480):
        return None
    # Table rules may cross the edges. No image or other paint inside.
    interior = box + (2, 2, -2, -2)
    if any(kind != "fill-text" and interior.intersects(bounds)
           for kind, bounds in source.get_bboxlog()):
        return None
    run = None
    for span in source.get_texttrace():
        chars = [ch for ch in span["chars"] if pdf.Point(ch[2]) in box]
        if not chars:
            continue
        if (run or span["dir"] != (1, 0) or span["type"] != 0 or span["opacity"] != 1
                or span["color"] in ((1,), (1, 1, 1), 1)
                or any(gid <= 0 or abs(origin[1] - chars[0][2][1]) > .2
                       or bounds[0] < box.x0 or bounds[2] > box.x1
                       for _, gid, origin, bounds in chars)
                or any(a[2][0] >= b[2][0] for a, b in zip(chars, chars[1:]))):
            return None
        run = chars
    return run


def _aligned_prefix(chars, text, records):
    """Require every primary fragment to match its exact slice, including punctuation."""
    if (len(chars) != len(text) or not text.isascii() or not text.isprintable()
            or not text[0].isdigit() or any(c.isalpha() for c in text)):
        return False
    by_glyph, by_char = {}, {}
    coverage = [0] * len(chars)
    # Font bounding boxes can overlap. Use the advances on this baseline.
    edges = [origin[0] for _, _, origin, _ in chars] + [chars[-1][3][2]]
    centers = [(left + right) / 2 for left, right in zip(edges, edges[1:])]
    for (_, gid, _, _), c in zip(chars, text):
        if by_glyph.setdefault(gid, c) != c or by_char.setdefault(c, gid) != gid:
            return False
    for record in records:
        left, top, right, bottom = record["bbox"]
        indices = [i for i, x in enumerate(centers) if left <= x < right]
        if (not top <= chars[0][2][1] < bottom
                or "".join(text[i] for i in indices).strip() != record["text"]):
            return False
        for i in indices:
            coverage[i] += 1
    # Only the leading digit may be absent. A shared punctuation glyph at
    # two fragment boundaries must be represented just once in the new run.
    return (coverage[0] == 0 and text[0] in text[1:]
            and all(n == 1 or (n == 2 and not c.isdigit())
                    for c, n in zip(text[1:], coverage[1:])))


def corroborate_numeric_order(document, page, note, records, secondary, threshold):
    """Recover a missed leading digit only with independent glyph-aligned reads.

    Keep the numeric-order review open and preserve both previous readings.
    Incomplete evidence must never change the primary text or its locations.
    """
    previous = note["candidate"]
    if (document is None or secondary is None or note.get("status") != "numeric_order_changed"
            or len(records) < 2 or not previous.isascii() or any(c.isalpha() for c in previous)
            or any(not any(c.isdigit() for c in line["text"]) for line in records)
            or previous != " ".join(line["text"] for line in records)):
        return previous
    try:
        import numpy as np
        import pymupdf as pdf

        source = document[page.page_number - 1]
        if (source.rotation or tuple(page.bbox[:2]) != (0, 0)
                or abs(source.rect.width - page.width) > .01
                or abs(source.rect.height - page.height) > .01):
            return previous
        box = pdf.Rect(note["bbox"])
        chars = _numeric_span(source, box, pdf)
        if not chars:
            return previous
        clip = (pdf.Rect(chars[0][3]) | pdf.Rect(chars[-1][3])) & box
        images = [np.asarray(source.get_pixmap(clip=clip, dpi=dpi, alpha=False,
                                              colorspace=pdf.csRGB).pil_image())
                  for dpi in (216, 288, 360)]
        reads = secondary.recognize(images)
        if len(reads) != len(images):
            return previous
        text = reads[0][0]
        if (not all(t == text and max(.95, threshold) <= score <= 1 for t, score in reads)
                or not _aligned_prefix(chars, text, records)):
            return previous
        merged = dict(records[0], line_id="ocr-cell-consensus", line_index=1,
                      paragraph_index=1, paragraph_line_index=1, text=text, bbox=tuple(clip),
                      confidence=round(float(min(score for _, score in reads)), 4))
    except Exception:
        return previous
    note.update(candidate=text, ordered_reading=previous, primary_fragments=list(records),
                cell_evidence="secondary_glyph_aligned")
    records[:] = [merged]
    return text

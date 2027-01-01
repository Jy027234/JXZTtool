"""Recheck apparent omissions on pages with a demonstrably displaced CID layer."""

from math import ceil, floor


def _overlaps(a, b):
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def _bounds(item):
    return item["x0"], item["top"], item["x1"], item["bottom"]


class _View:
    def __init__(self, page, image):
        import numpy as np

        self.rgb = np.asarray(image)
        self.sx = image.width / page.width
        self.sy = image.height / page.height
        self.ink = self.rgb.min(axis=2) < 255

    def pixels(self, box):
        x, y, r, b = box
        return (max(0, floor(x * self.sx)), max(0, floor(y * self.sy)),
                min(self.rgb.shape[1], ceil(r * self.sx)), min(self.rgb.shape[0], ceil(b * self.sy)))

    def crop(self, box):
        x, y, r, b = self.pixels(box)
        return self.rgb[y:b, x:r]

    def outside(self, box, regions):
        x, y, r, b = self.pixels(box)
        left = self.ink[y:b, x:r].copy()
        for region in regions:
            x0, y0, x1, y1 = self.pixels(region)
            left[max(0, y0-y):y1-y, max(0, x0-x):x1-x] = False
        return left

    def residual(self, box, lines, edges):
        """Subtract only corroborated text and continuous native ruling strokes."""
        x, y, r, b = self.pixels(box)
        if not self.ink[y:b, x:r].any():
            return None
        left = self.outside(box, lines)
        if not left.any():
            return []
        matched = []
        for edge in edges:
            x0, y0, x1, y1 = self.pixels(edge)
            # Only real, thin, straight PDF edges. A short dash or a fragment
            # of a letter within the bounding rectangle is not a proven rule.
            if edge[0] == edge[2] and y1 - y0 >= 2 * (b-y):
                for i in range(max(x, x0-ceil(self.sx/2)), min(r, x1+ceil(self.sx/2)+1)):
                    if self.ink[y0+1:y1-1, i].all() and left[:, i-x].any():
                        left[max(0, y0-y):y1-y, i-x] = False
                        matched.append(edge)
            elif edge[1] == edge[3] and x1 - x0 >= 2 * (r-x):
                for j in range(max(y, y0-ceil(self.sy/2)), min(b, y1+ceil(self.sy/2)+1)):
                    if self.ink[j, x0+1:x1-1].all() and left[j-y, :].any():
                        left[j-y, max(0, x0-x):x1-x] = False
                        matched.append(edge)
        return None if left.any() else list(dict.fromkeys(matched))


def _image_review(views, failure, pictures, nearby, verified, disagreement):
    """Triage only. Even the smallest uncovered mark stays in the review area."""
    import numpy as np

    box = failure["bbox"]
    rows = [row["bbox"] for row in nearby]
    outside_image = uncovered = False
    bounds = []
    for view in views:
        # Distinguish ink *outside all rows* from ink inside an unconfirmed
        # row. Neither image geometry nor unverified rows can clear a failure.
        if view.outside(box, rows).any():
            uncovered = True
            outside_image |= bool(view.outside(box, rows + pictures).any())
        ink = view.outside(box, verified)
        if ink.any():
            x, y, _, _ = view.pixels(box)
            xs = np.flatnonzero(ink.any(axis=0))
            ys = np.flatnonzero(ink.any(axis=1))
            bounds.append(((x + int(xs[0])) / view.sx, (y + int(ys[0])) / view.sy,
                           (x + int(xs[-1]) + 1) / view.sx, (y + int(ys[-1]) + 1) / view.sy))
    if bounds:
        failure["review_bbox"] = [
            max(box[0], min(b[0] for b in bounds)), max(box[1], min(b[1] for b in bounds)),
            min(box[2], max(b[2] for b in bounds)), min(box[3], max(b[3] for b in bounds)),
        ]
    failure["image_detail"] = (
        "outside_image_ink" if outside_image else "image_without_line" if not nearby
        else "image_uncovered_ink" if uncovered else "image_line_conflict" if disagreement
        else "image_line_unconfirmed"
    )


def _reading(recognize, crop, threshold):
    h, w = crop.shape[:2]
    if not (8 <= h <= 180 and 4 <= w <= min(2048, 45*h)):
        return None
    try:
        [(text, score)], _ = recognize([crop.copy()])
        if isinstance(text, str) and text.strip() and threshold <= float(score) <= 1:
            return text.strip(), round(float(score), 4)
    except Exception:
        # A failed optional comparison cannot clear an existing exception.
        return None


def _isolated_reading(views, box, recognize, threshold):
    """Never reconstruct a word cut by a crop or infer text from a picture."""
    import numpy as np

    readings = []
    for view in views:
        crop = view.crop(box)
        ink = crop.min(axis=2) < 255
        y, x = np.nonzero(ink)
        if (not len(x) or x.min() == 0 or y.min() == 0
                or x.max() == ink.shape[1]-1 or y.max() == ink.shape[0]-1
                or not ink[y.min():y.max()+1].any(axis=1).all()
                or x.max()-x.min() < y.max()-y.min()):
            return None
        result = _reading(recognize, crop, max(.92, threshold))
        if not result or sum(c.isalnum() for c in result[0]) < 2:
            return None
        readings.append(result)
    if readings[0][0] == readings[1][0]:
        return readings[0][0], min(score for _, score in readings)


def review_displaced_regions(page, rendered, failures, lines, tables, recognize, threshold):
    """Re-read the located rows, without trusting the damaged layer's text or centre.

    Keep all exceptions unless every non-white pixel is accounted for in BOTH
    renders. Never use a masked table crop as evidence for a blank region.
    """
    if not failures or not lines or not callable(recognize):
        return [], []
    width, height = page.width, page.height
    if (not (0 < width <= 1440 and 0 < height <= 1440 and width*height <= 900_000)
            or tuple(getattr(page, "mediabox", None) or (0, 0, width, height)) != (0, 0, width, height)):
        return [], []
    for failure in failures:
        failure["region_reason"] = "unverified_region"
    try:
        dpi = 240 if rendered.width < 3 * width else 300
        sharp = page.to_image(resolution=dpi).original.convert("RGB")
        if sharp.size == rendered.size:
            return [], []
        views = [_View(page, rendered), _View(page, sharp)]
        pictures = [_bounds(obj) for obj in getattr(page, "images", ()) or ()]
        edges = [_bounds(edge) for edge in getattr(page, "edges", ()) or ()
                 if edge.get("object_type") in ("line", "rect_edge")
                 and max(edge["width"], edge["height"]) >= 24]
    except Exception:
        return [], []

    evidence, recovered, pending = [], [], []
    confirmed = {}
    retries = 0
    for failure in failures:
        box = failure["bbox"]
        if any(_overlaps(box, table) for table in tables):
            failure["region_reason"] = "masked_table"
            pending.append(failure)
            continue
        image = [picture for picture in pictures if _overlaps(box, picture)]
        nearby = [row for row in lines if _overlaps(box, row["bbox"])]
        verified = []
        disagreement = any(row.get("review_reason") in (
            "ocr_text_conflict", "ocr_numeric_conflict", "native_ocr_conflict",
        ) for row in nearby)
        for row in nearby:
            if (row.get("source_kind") != "pdf_ocr_fallback" or row.get("review_reason")
                    or not max(threshold, .8) <= (row.get("confidence") or 0) <= 1):
                continue
            key = tuple(row["bbox"])
            if key not in confirmed and len(confirmed) < 16:
                confirmed[key] = _reading(recognize, views[1].crop(key), max(threshold, .8))
            result = confirmed.get(key)
            if result and "".join(result[0].split()) == "".join(row["text"].split()):
                verified.append(key)
            elif result:
                disagreement = True

        rules = [edge for edge in edges if _overlaps(box, edge)] if not image else []
        coverage = [view.residual(box, verified, rules) for view in views]
        if coverage[0] is not None and coverage[0] == coverage[1]:
            used = coverage[0]
            reason = ("verified_line_and_rules" if used and verified else
                      "verified_rules" if used else "verified_line_coverage")
            evidence.append(dict(bbox=box, reason=reason, line_bboxes=verified,
                                 rule_bboxes=sorted(used), verification_dpi=dpi))
            continue

        if (not image and not nearby and not rules and retries < 4
                and not any(_overlaps(box, row["bbox"]) for row in recovered)):
            retries += 1
            result = _isolated_reading(views, box, recognize, threshold)
            if result:
                recovered.append(dict(text=result[0], confidence=result[1], bbox=tuple(box),
                                      page_width=width, page_height=height, source_kind="pdf_ocr_fallback",
                                      region_retry=True))
                evidence.append(dict(bbox=box, reason="recovered_text", verification_dpi=dpi,
                                     confidence=result[1]))
                continue

        if image:
            _image_review(views, failure, image, nearby, verified, disagreement)
        failure["region_reason"] = (
            "image_overlap" if image else "line_not_confirmed" if len(verified) < len(nearby)
            else "uncovered_ink"
        )
        pending.append(failure)
    failures[:] = pending
    return evidence, recovered

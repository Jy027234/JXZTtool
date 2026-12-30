"""Geometry checks for missing PDF glyphs in a displaced text layer."""

from collections import Counter
import re
from typing import Any, Mapping, Sequence


_CID = re.compile(r"\(cid:\d+\)")


def has_offpage_cid_lines(page: Any, lines: Sequence[Any]) -> bool:
    """Require multiple lost lines and actual glyphs outside the raster.

    A CID literal in ordinary text, one stray glyph, or a cropped page does
    not justify switching from local region recognition to a whole-page pass.
    """
    if not any("(cid:" in line.text for line in lines):
        return False
    width, height = page.width, page.height
    bounds = (0, 0, width, height)
    if (width <= 0 or height <= 0 or tuple(getattr(page, "bbox", bounds)) != bounds
            or tuple(getattr(page, "cropbox", None) or bounds) != bounds):
        return False

    def outside(x0, top, x1, bottom):
        return x1 <= 0 or bottom <= 0 or x0 >= width or top >= height

    lost = [
        _CID.findall(line.text) for line in lines
        if outside(line.x0, line.top, line.x1, line.bottom) and _CID.search(line.text)
    ]
    if len(lost) < 2:
        return False
    needed = Counter(token for tokens in lost for token in tokens)
    for char in getattr(page, "chars", ()) or ():
        if not isinstance(char, Mapping) or char.get("text") not in needed:
            continue
        try:
            box = tuple(float(char[k]) for k in ("x0", "top", "x1", "bottom"))
        except (KeyError, ValueError, TypeError):
            continue
        if outside(*box):
            needed[char["text"]] -= 1
    return all(count <= 0 for count in needed.values())

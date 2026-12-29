"""Geometry for full-page scans. Never infer text from neighbouring cells."""

from __future__ import annotations

from bisect import bisect_right
from typing import Any


def ruled_grid(image: Any) -> tuple[list[int], list[int]] | None:
    """Find one large, closed grid of continuous horizontal and vertical rules."""
    try:
        import numpy as np
    except ImportError:
        return None
    ink = np.asarray(image.convert("L")) < 200
    if ink.ndim != 2 or not ink.size:
        return None
    height, width = ink.shape

    def rules(density: Any, threshold: float) -> list[int]:
        indices = np.flatnonzero(density >= threshold)
        if not len(indices):
            return []
        # One representative pixel per thin rule. Broad shaded bands aren't rules.
        bands = np.split(indices, np.flatnonzero(np.diff(indices) > 1) + 1)
        return [int(band[density[band].argmax()]) for band in bands
                if len(band) <= max(3, len(density) * 0.008)]

    xs = rules(ink.mean(axis=0), 0.25)
    if not 3 <= len(xs) <= 40 or xs[-1] - xs[0] < width * 0.45:
        return None
    ys = rules(ink[:, xs[0]:xs[-1]].mean(axis=1), 0.95)
    # Discard page rules above or below the actual verticals.
    while len(ys) >= 4 and ink[ys[0]:ys[1], xs].mean() < 0.9:
        ys.pop(0)
    while len(ys) >= 4 and ink[ys[-2]:ys[-1], xs].mean() < 0.9:
        ys.pop()
    if not 4 <= len(ys) <= 150 or ys[-1] - ys[0] < height * 0.25:
        return None
    if min(np.diff(ys)) < height * 0.006 or min(np.diff(xs)) < width * 0.025:
        return None
    if any(ink[top:bottom, xs].mean(axis=0).min() < 0.9
           for top, bottom in zip(ys, ys[1:])):
        return None  # open / merged cells
    return xs, ys


def grid_cells(lines: list[dict[str, Any]], xs: list[float], ys: list[float]):
    """Bind boxes to real cells. Reject ambiguous geometry and never shift blanks."""
    cells = [["" for _ in xs[1:]] for _ in ys[1:]]
    outside = []
    located = []
    for line in lines:
        x0, top, x1, bottom = line["bbox"]
        if bottom <= ys[0] or top >= ys[-1]:
            outside.append(line)
            continue
        col = bisect_right(xs, x0) - 1
        row = bisect_right(ys, top) - 1
        if not (0 <= col < len(xs) - 1 and 0 <= row < len(ys) - 1
                and x1 < xs[col + 1] and bottom < ys[row + 1]):
            return None
        if cells[row][col]:
            return None  # no guessing within multiline cells
        cells[row][col] = line["text"]
        located.append(dict(line, row_index=row, col_index=col))
    if sum(sum(bool(c) for c in row) >= 2 for row in cells) < 3:
        return None
    located.sort(key=lambda line: (line["row_index"], line["col_index"]))
    return cells, located, outside


def column_groups(lines: list[dict[str, Any]], width: float, height: float):
    """Require repeated aligned pairs, a clear gutter and substantial text on both sides."""
    if width <= 0 or height <= 0 or len(lines) < 8:
        return None
    rows: list[list[dict[str, Any]]] = []
    for line in lines:
        _, top, _, bottom = line["bbox"]
        if rows:
            _, prev_top, _, prev_bottom = rows[-1][0]["bbox"]
            overlap = min(prev_bottom, bottom) - max(prev_top, top)
            if overlap > 0.55 * min(bottom - top, prev_bottom - prev_top):
                rows[-1].append(line)
                continue
        rows.append([line])

    paired = [i for i, row in enumerate(rows) if len(row) == 2]
    if len(paired) < 4 or any(len(row) > 2 for row in rows):
        return None
    first, last = paired[0], paired[-1]
    if rows[last][0]["bbox"][1] - rows[first][0]["bbox"][1] < height * 0.2:
        return None
    left, right = [], []
    for row in rows[first:last + 1]:
        sides = set()
        for line in row:
            x0, _, x1, _ = line["bbox"]
            if x1 <= width * 0.48:
                left.append(line)
                sides.add(0)
            elif x0 >= width * 0.52:
                right.append(line)
                sides.add(1)
            else:
                return None
        if len(sides) != len(row):
            return None
    for side in (left, right):
        if sum(line["bbox"][2] - line["bbox"][0] >= width * 0.16
               for line in side) < max(4, len(side) * 0.6):
            return None
    # Keep single lines outside the paired area (titles, footers) in place.
    return [[row[0]] for row in rows[:first]] + [left, right] + [
        [row[0]] for row in rows[last + 1:]
    ]

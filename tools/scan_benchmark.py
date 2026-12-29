"""Offline synthetic OCR workload. Render pixels only, with no text layer."""

from pathlib import Path
import sys
import pymupdf as pdf

COUNT = 1235


def kind(n):
    return (
        "columns",
        "grid",
        "body",
        "body",
        "body",
        "body",
        "body",
        "body",
        "body",
        "body",
    )[(n - 1) % 10]


def draw(n):
    with pdf.open() as source:
        page = source.new_page(width=360, height=432)

        def line(x, y, text, size=13):
            page.insert_text((x, y), text, fontsize=size, fontname="helv")

        line(24, 35, f"Inspection sheet {n:04}", 17)
        page.draw_line((23, 47), (336, 47))
        if kind(n) == "columns":
            for x, words in [
                (
                    22,
                    [
                        "Alpha",
                        "Bravo",
                        "Charlie",
                        "Delta",
                        "Echo",
                        "Foxtrot",
                        "Golf",
                        "Hotel",
                    ],
                ),
                (
                    209,
                    [
                        "Juliet",
                        "Kilo",
                        "Lima",
                        "Mike",
                        "November",
                        "Oscar",
                        "Papa",
                        "Quebec",
                    ],
                ),
            ]:
                for i, word in enumerate(words):
                    line(x, 82 + 36 * i, f"{word} check")
        elif kind(n) == "grid":
            for x in [22, 169, 253, 336]:
                page.draw_line((x, 64), (x, 352), width=0.6)
            for i in range(9):
                page.draw_line((22, 64 + 36 * i), (336, 64 + 36 * i), width=0.6)
            for i, key in enumerate(
                [
                    "Station",
                    "Rotor",
                    "Seal",
                    "Filter",
                    "Valve",
                    "Frame",
                    "Panel",
                    "Sensor",
                ]
            ):
                y = 88 + 36 * i
                line(30, y, key)
                line(179, y, str((n + i) * 13 % 997) if i else "Count")
                line(263, y, "Review" if i else "State")
        else:
            for i, text in enumerate(
                [
                    "Review the service record.",
                    "Compare the installation date.",
                    "Inspect each panel and fastener.",
                    "Record any visible damage.",
                    "Check the seal and the housing.",
                    "Measure the clearance again.",
                    "Identify the affected assembly.",
                    "Refer findings for review.",
                ]
            ):
                line(23, 82 + 36 * i, text)
        line(24, 398, f"Control {100000 + n * 17}", 14)
        return page.get_pixmap(dpi=144, colorspace=pdf.csGRAY, alpha=False).tobytes(
            "png"
        )


def build(count):
    path = Path("tmp/scan-benchmark") / f"synthetic-{count}.pdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise FileExistsError(path)
    with pdf.open() as d:
        for n in range(1, count + 1):
            pg = d.new_page(width=360, height=432)
            pg.insert_image(pg.rect, stream=draw(n))
        d.save(path, no_new_id=True, deflate=True, garbage=3)
    with pdf.open(path) as d:
        assert len(d) == count and all(
            not page.get_text() and len(page.get_images()) == 1 for page in d
        )
    return path


if __name__ == "__main__":
    build(int(sys.argv[1]) if len(sys.argv) > 1 else COUNT)

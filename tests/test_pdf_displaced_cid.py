"""Regression checks for PDF glyphs whose coordinates point at blank space."""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from parsecore.ocr import RapidOcrEngineAdapter
from parsecore.parsers import (
    PdfTextParser,
    _displaced_cid_layer,
    _extract_pdfplumber_layout,
    _page_text_lines,
)


class LocalEngine(RapidOcrEngineAdapter):
    def __init__(self, result):
        super().__init__(object())
        self.result = result
        self.calls = []

    def __call__(self, array, *, full_pdf_page=False):
        self.calls.append((full_pdf_page, bool((array[70, 25] == 255).all())))
        return self.result, {}


def sample_page():
    cid = "(cid:7)" * 6
    lines = [
        dict(text=text, x0=10, x1=110, top=y, bottom=y + 10)
        for y, text in [(5, "Readable label"), (25, cid), (45, cid), (130, cid)]
    ]
    image = Image.new("RGB", (120, 120), "white")
    draw = ImageDraw.Draw(image)
    for y in (5, 25, 65):
        draw.rectangle((10, y, 110, y + 9), fill="black")
    return SimpleNamespace(
        width=120, height=120, images=[], chars=[{"text": "(cid:7)"}] * 18,
        extract_text=lambda: "\n".join(line["text"] for line in lines),
        extract_text_lines=lambda: lines,
        to_image=Mock(return_value=SimpleNamespace(original=image)),
        find_tables=lambda: [],
    )


def result(y, text):
    return [[[10, y], [100, y], [100, y + 9], [10, y + 9]], text, 0.98]


class DisplacedLayerTests(TestCase):
    def setUp(self):
        self.page = sample_page()
        self.parser = PdfTextParser(media_types=["application/pdf"], extensions=[".pdf"])

    def test_one_masked_pass_preserves_native_text_and_avoids_duplicate(self):
        engine = LocalEngine([result(5, "Readable label"), result(25, "Recovered")])
        with patch.object(self.parser, "_ensure_pdf_ocr_engine", return_value=(engine, None, 0)):
            text, reason, error, stats = self.parser._maybe_recover_page_with_ocr(
                self.page, [(10, 65, 110, 75)], 1, self.page.extract_text(),
            )
        self.assertEqual((reason, error), ("cid_dense", None))
        self.page.to_image.assert_called_once()
        self.assertEqual(engine.calls, [(True, True)])
        self.assertEqual(text.splitlines(), ["Readable label", "", "Recovered"])
        self.assertEqual(stats.ocr_lines[0]["source_kind"], "pdf_native_text")
        self.assertEqual(stats.ocr_region_failures, [])

    def test_missing_visible_line_remains_reviewable_and_uncached(self):
        for results in ([], [result(90, "Other row")]):
            with self.subTest(results=results):
                engine = LocalEngine(results)
                cache = Mock(enabled=True)
                cache.get_entry.return_value = None
                document = SimpleNamespace(pages=[self.page])
                with patch("pdfplumber.open", return_value=nullcontext(document)), patch.object(
                    self.parser, "_ensure_pdf_ocr_engine", return_value=(engine, None, 0),
                ):
                    layout, = _extract_pdfplumber_layout(
                        "synthetic.pdf", min_rows=2, min_cols=2, layout_reading_order_enabled=False,
                        ocr_page_text_fn=self.parser._maybe_recover_page_with_ocr,
                        ocr_cache=cache, ocr_cache_identity=("local", "test"),
                        figure_page_numbers=set(), word_page_numbers=set(),
                    )
                cache.put.assert_not_called()
                self.assertIn("Readable label", layout.text_without_tables)
                self.assertNotIn("(cid:", layout.text_without_tables)
                self.assertEqual(layout.ocr_error_reason, None if results else "empty_ocr_text")
                self.assertEqual(bool(layout.ocr_fallback_reason), bool(results))
                self.assertEqual(layout.ocr_region_failures, [
                    {"bbox": [10, 25, 110, 35], "reason": "unrecovered_text"},
                ])

    def test_literal_cid_and_ambiguous_coordinates_do_not_switch_strategy(self):
        page = self.page
        page.cropbox = (5, 5, 115, 115)
        self.assertIsNone(_displaced_cid_layer(page, _page_text_lines(page), 110))
        page.cropbox = None
        page.chars = [{"text": c} for c in page.extract_text()]
        self.assertIsNone(_displaced_cid_layer(page, _page_text_lines(page), 110))
        page.to_image.assert_not_called()

    def test_existing_whole_page_path_does_not_trust_displaced_coordinates(self):
        engine = LocalEngine([result(90, "Readable page")])
        with patch.object(self.parser, "_ensure_pdf_ocr_engine", return_value=(engine, None, 0)), patch(
            "parsecore.parsers._ocr_enhancement_regions", return_value=[],
        ):
            text, reason, error, stats = self.parser._maybe_recover_page_with_ocr(
                self.page, [], 1, self.page.extract_text(),
            )
        self.assertEqual((text, reason, error), ("Readable page", "cid_dense", None))
        self.page.to_image.assert_called_once()
        self.assertIsNone(stats.verified_native_lines)
        self.assertEqual(stats.ocr_region_failures, [])

"""Missing glyphs can be off the page even without a majority of bad lines."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from parsecore.config import OcrProviderSettings
from parsecore.ocr import RapidOcrEngineAdapter
from parsecore.parsers import PdfTextParser, _page_text_lines
from parsecore.pdf_body_recovery import has_offpage_cid_lines


class LocalReader(RapidOcrEngineAdapter):
    def __init__(self):
        super().__init__(object())
        self.calls = []

    def __call__(self, image, *, full_pdf_page=False):
        self.calls.append((full_pdf_page, bool((image[75, 20] == 255).all())))
        return [[[[10, 32], [90, 32], [90, 40], [10, 40]], "Recovered row", 0.98]], {}


def page_with_lost_glyphs(*, dense=False):
    token = "(cid:705)"
    lines = []
    chars = []

    def add(text, y):
        row = dict(text=text, x0=10, x1=90, top=y, bottom=y + 8)
        lines.append(row)
        chars.extend([dict(row, text=token)] * text.count(token))

    add("Readable", 6)
    add(token * (6 if dense else 1), 32)
    add(token, 130)
    add(token, 150)
    if dense:
        for y in (18, 44, 55, 91, 104):
            add("Label", y)
    image = Image.new("RGB", (120, 120), "white")
    draw = ImageDraw.Draw(image)
    for y in (6, 32, 72):
        draw.rectangle((10, y, 90, y + 7), fill="black")
    return SimpleNamespace(
        width=120, height=120, images=[], chars=chars,
        extract_text=lambda: "\n".join(line["text"] for line in lines),
        extract_text_lines=lambda: lines,
        to_image=Mock(return_value=SimpleNamespace(original=image)),
    )


class PdfBodyRecoveryTests(TestCase):
    def test_local_masked_recovery_for_sparse_or_minority_cid_lines(self):
        parser = PdfTextParser(media_types=["application/pdf"], extensions=[".pdf"])
        for dense, expected in [(False, "offpage_cid"), (True, "cid_dense")]:
            with self.subTest(dense=dense):
                page = page_with_lost_glyphs(dense=dense)
                engine = LocalReader()
                with patch.object(parser, "_ensure_pdf_ocr_engine", return_value=(engine, None, 0)):
                    text, reason, error, timings = parser._maybe_recover_page_with_ocr(
                        page, [(10, 72, 90, 80)], 1, page.extract_text(),
                    )
                self.assertEqual((reason, error), (expected, None))
                self.assertIn("Readable", text)
                self.assertIn("Recovered row", text)
                self.assertNotIn("(cid:", text)
                self.assertEqual(engine.calls, [(True, True)])
                self.assertEqual(timings.ocr_region_failures, [])
                page.to_image.assert_called_once()

    def test_offpage_line_boxes_require_matching_glyphs_and_uncropped_page(self):
        page = page_with_lost_glyphs()
        lines = _page_text_lines(page)
        self.assertTrue(has_offpage_cid_lines(page, lines))
        self.assertFalse(has_offpage_cid_lines(page, lines[:-1]))
        page.cropbox = (0, 0, 110, 110)
        self.assertFalse(has_offpage_cid_lines(page, lines))
        page.cropbox = None
        page.chars[-1].update(top=42, bottom=50)
        self.assertFalse(has_offpage_cid_lines(page, lines))
        page.chars = [{"text": letter} for letter in page.extract_text()]
        self.assertFalse(has_offpage_cid_lines(page, lines))

    def test_sparse_offpage_cids_do_not_trigger_a_remote_request(self):
        page = page_with_lost_glyphs()
        parser = PdfTextParser(
            media_types=["application/pdf"], extensions=[".pdf"],
            ocr_provider_settings=OcrProviderSettings(enabled=True, provider="custom"),
        )
        with patch.object(parser, "_ensure_pdf_ocr_engine") as init:
            result = parser._maybe_recover_page_with_ocr(page, [], 1, page.extract_text())
        init.assert_not_called()
        page.to_image.assert_not_called()
        self.assertEqual(result[:3], (None, None, None))

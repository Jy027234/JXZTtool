from contextlib import chdir
from functools import partial
from hashlib import sha256
from pathlib import Path

import pytest

from parsecore.bootstrap import build_runtime
from parsecore.evidence import read_pdf_pages
from parsecore.models import ParseRequest
from parsecore.parsers import PdfTextParser, _page_ocr
from parsecore.pdf_page_evidence import extract_pdf_pages
from tests.support import build_simple_pdf_bytes

pdf = pytest.importorskip("pymupdf")


@pytest.fixture
def report(tmp_path):
    pytest.importorskip("pdfplumber")
    path = tmp_path / "status.pdf"
    path.write_bytes(build_simple_pdf_bytes([["Maintenance Status", "Serial 123456", "Hours 10982"]]))
    return path


def test_page_evidence_switches(report):
    def parse(config=None, **opts):
        parser = PdfTextParser(media_types=("application/pdf",), extensions=(".pdf",), options=config)
        return parser.parse(ParseRequest(doc_id="status", file_path=str(report), options=opts))

    default = parse()
    assert "page_evidence" not in default[0].metadata
    config = {"post_process": {"page_evidence": True}}
    assert "page_evidence" not in parse(config, page_evidence=False)[0].metadata
    enriched = parse(config)
    assert [b.content for b in default] == [b.content for b in enriched]
    page, = enriched[0].metadata["page_evidence"]["pages"]
    assert (page["width"], page["height"], page["rotation"]) == (612, 792, 0)
    assert page["ocr"] == page["widgets"] == []
    assert "123456" in [w["text"] for w in page["words"]]


def test_display_geometry_excludes_widget_appearances(tmp_path):
    path = tmp_path / "widgets.pdf"
    with pdf.open() as doc:
        page = doc.new_page(width=400, height=600)
        page.insert_text((40, 30), "Native")
        for i, value in enumerate(["Visible", "Hidden", "Password", "PrintOnly", "", "Invisible"]):
            field = pdf.Widget()
            field.field_name = f"field{i}"
            field.field_type = pdf.PDF_WIDGET_TYPE_TEXT
            field.field_value = value
            field.rect = pdf.Rect(40, 50 + i * 35, 160, 80 + i * 35)
            if value == "Password":
                field.field_flags = pdf.PDF_TX_FIELD_IS_PASSWORD
            annot = page.add_widget(field)
            if value in ("Hidden", "PrintOnly", "Invisible"):
                doc.xref_set_key(annot.xref, "F", {"Hidden": "2", "PrintOnly": "36", "Invisible": "1"}[value])
        page.set_rotation(90)
        doc.save(path)

    page, = extract_pdf_pages(path)["pages"]
    assert (page["width"], page["height"], page["rotation"]) == (600, 400, 90)
    word, = page["words"]
    assert word["text"] == "Native"
    assert word["bbox"][1] == pytest.approx(40)
    assert page["widgets"] == [{"name": "field0", "text": "Visible", "bbox": [520, 40, 550, 160]}]


def test_all_pages_and_both_ocr_bands(tmp_path):
    pytest.importorskip("numpy")
    path = tmp_path / "rotated.pdf"
    with pdf.open() as doc:
        for _ in range(7):
            doc.new_page(width=400, height=600).set_rotation(90)
        doc.save(path)
    shapes = []

    def engine(image):
        shapes.append(image.shape)
        offset = 360 if len(shapes) % 2 == 0 else 0
        y = 390 - offset
        seam = [(20, y), (200, y), (200, y+20), (20, y+20)]
        box = [(20, 230), (200, 230), (200, 300), (20, 300)]
        return [(box, "Read", .93), (box, "Weak", .3), (seam, "Mid", .92)], 0

    result = extract_pdf_pages(path, ocr_requested=True, recognize=partial(_page_ocr, engine, .5))
    assert shapes == [(440, 1200, 3)] * 14
    assert result["page_count"] == 7 and result["ocr_enabled"]
    assert [p["page"] for p in result["pages"]] == list(range(1, 8))
    for page in result["pages"]:
        assert page["ocr"] == [
            {"text": "Read", "confidence": .93, "bbox": [10, 115, 100, 150]},
            {"text": "Mid", "confidence": .92, "bbox": [10, 195, 100, 205]},
            {"text": "Read", "confidence": .93, "bbox": [10, 295, 100, 330]},
        ]


def test_last_page_failure_cannot_return_partial_evidence(tmp_path):
    path = tmp_path / "oversize.pdf"
    with pdf.open() as doc:
        for _ in range(7):
            doc.new_page()
        doc.new_page(width=2500)
        doc.save(path)
    assert extract_pdf_pages(path) == {"pages": [], "error": "unsupported_page_size"}


def test_failed_or_truncated_observations(report):
    assert extract_pdf_pages(report, ocr_requested=True)["error"] == "local_ocr_unavailable"
    result = extract_pdf_pages(report, ocr_requested=True, recognize=lambda *_: [{}] * 1001)
    assert result == {"pages": [], "error": "page_evidence_truncated"}
    report.write_bytes(b"invalid")
    assert extract_pdf_pages(report)["error"] == "page_evidence_failed"


def test_pages_require_formal_snapshot(report):
    report.write_bytes(build_simple_pdf_bytes([[f"Page {i} APU report"] for i in range(1, 9)]))
    config = Path(__file__).resolve().parents[1] / "parsecore.toml"
    with chdir(report.parent):
        runtime = build_runtime(config)
        scope = {"doc_id": "report", "tenant_id": "case1"}
        query = dict(**scope, run_id="unpublished", source_sha256=sha256(report.read_bytes()).hexdigest())
        with pytest.raises(ValueError, match="no_formal_publication"):
            read_pdf_pages(runtime, **query)
        request = ParseRequest(**scope, file_path=str(report),
                               options={"page_evidence": True, "enable_ocr": False})
        runtime.submit(request)
        query["run_id"] = runtime.publication_state(**scope)["active_run_id"]
        report.write_bytes(build_simple_pdf_bytes([["Maintenance Status", "Serial 654321", "Hours 10982"]]))
        found = read_pdf_pages(runtime, **query)
        assert found["is_formal_version"] and found["page_evidence"]["page_count"] == 8
        last = found["page_evidence"]["pages"][-1]
        assert last["page"] == 8 and "8" in [w["text"] for w in last["words"]]
        with pytest.raises(ValueError, match="source_mismatch"):
            read_pdf_pages(runtime, **{**query, "source_sha256": "0" * 64})
        runtime.submit(request)
        with pytest.raises(ValueError, match="publication_rejected_stale"):
            read_pdf_pages(runtime, **query)

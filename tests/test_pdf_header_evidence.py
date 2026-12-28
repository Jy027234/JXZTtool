"""Header observations never replace body text or select a different run."""
from contextlib import chdir
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest

from parsecore.bootstrap import build_runtime
from parsecore.evidence import read_pdf_header
from parsecore.models import ParseRequest
from parsecore.parsers import PdfTextParser, _pdf_header_evidence
from tests.support import build_simple_pdf_bytes


@pytest.fixture
def report(tmp_path):
    pytest.importorskip("pdfplumber")
    path = tmp_path / "status.pdf"
    path.write_bytes(build_simple_pdf_bytes([["Engine Information", "ESN 123456",
                                              "Total Counters: 105:42 FH, 60 FC"],
                                             ["ESN 654321"]]))
    return path


def test_header_is_opt_in_and_obeys_disabled_ocr(report):
    parser = PdfTextParser(media_types=("application/pdf",), extensions=(".pdf",))
    def parse(**options):
        return parser.parse(ParseRequest(doc_id="status", file_path=str(report), options=options))
    default = parse()
    assert "header_evidence" not in default[0].metadata
    with patch.object(parser, "_ensure_pdf_ocr_engine", side_effect=AssertionError):
        enriched = parse(header_evidence=True, enable_ocr=False)
    assert [block.content for block in default] == [block.content for block in enriched]
    header = enriched[0].metadata["header_evidence"]
    assert (header["width"], header["height"], header["page"]) == (612, 792, 1)
    native, = header["channels"]
    assert native["name"] == "native"
    values = {token["text"]: token for token in native["tokens"]}
    assert values["123456"]["bbox"][0] > values["ESN"]["bbox"][0]
    assert "654321" not in values


def test_independent_rasters_map_to_the_same_display_box(report):
    def engine(image):
        h, w = image.shape[:2]
        box = [(w * x, h * y) for x, y in ((.1, .2), (.3, .2), (.3, .4), (.1, .4))]
        return [(box, "123456", .91), (box, "faint", .12)], 0
    result = _pdf_header_evidence(report, engine=engine, threshold=.5, ocr_requested=True)
    native, first, second = result["channels"]
    assert [ch["name"] for ch in (native, first, second)] == ["native", "ocr_144", "ocr_216"]
    assert first["tokens"] == second["tokens"] == [
        {"bbox": [61.2, 63.36, 183.6, 126.72], "text": "123456", "confidence": .91}
    ]


def test_missing_local_ocr_is_explicit(report):
    header = _pdf_header_evidence(report, engine=None, threshold=.5, ocr_requested=True)
    assert header["error"] == "local_ocr_unavailable"


def test_without_native_words_uses_third_scale_and_keeps_low_scores_out(report):
    report.write_bytes(build_simple_pdf_bytes([[]]))
    def weak(image):
        return [([(2, 2), (15, 2), (15, 10), (2, 10)], "ambiguous", .15)], 0
    result = _pdf_header_evidence(report, engine=weak, threshold=.5, ocr_requested=True)
    assert result["channels"] == [{"name": f"ocr_{dpi}", "tokens": []} for dpi in (144, 180, 216)]


def test_header_pinned_to_sealed_original(report):
    config = Path(__file__).resolve().parents[1] / "parsecore.toml"
    with chdir(report.parent):
        runtime = build_runtime(config)
        scope = {"doc_id": "report", "tenant_id": "case1"}
        request = ParseRequest(**scope, file_path=str(report),
                               options={"header_evidence": True, "enable_ocr": False})
        runtime.submit(request)
        run_id = runtime.publication_state(**scope)["active_run_id"]
        assert run_id
        query = dict(**scope, run_id=run_id, source_sha256=sha256(report.read_bytes()).hexdigest())
        report.write_bytes(build_simple_pdf_bytes([["Engine Information", "ESN 654321"]]))
        found = read_pdf_header(runtime, **query)
        assert "123456" in str(found["header"]) and "654321" not in str(found["header"])
        with pytest.raises(ValueError, match="source_mismatch"):
            read_pdf_header(runtime, **{**query, "source_sha256": "0" * 64})
        runtime.submit(request)
        with pytest.raises(ValueError, match="publication_rejected_stale"):
            read_pdf_header(runtime, **query)

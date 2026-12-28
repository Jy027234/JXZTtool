from contextlib import chdir
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest

from parsecore.bootstrap import build_runtime
from parsecore.evidence import iter_fields, read_field
from parsecore.models import ParseRequest
from parsecore.publication import ValidationStatus
from parsecore.validation import ValidationReport


@pytest.fixture
def engine(tmp_path):
    config = Path(__file__).resolve().parents[1] / "parsecore.toml"
    with chdir(tmp_path):
        yield build_runtime(config)


def _publish(engine, hours=1200, *, form=False):
    wb = pytest.importorskip("openpyxl").Workbook()
    sheet = wb.active
    if form:
        sheet.title = "Form"
        sheet["A8"], sheet["B8"], sheet["D8"] = "Serial", "DEMO", "Unused"
        sheet.merge_cells("B8:C8")
        sheet["A10"], sheet["B10"] = "Counters", "1200:30 FH, 711 FC"
        sheet.merge_cells("B10:C10")
        sheet["D10"], sheet["G10"] = "Date", "09-APR-2019"
        sheet.merge_cells("D10:F10")
    else:
        sheet.title = "Operations"
        for col, pair in enumerate([("Serial", "DEMO"), ("TSN (h)", hours), ("CSN (cycles)", 711)], 4):
            sheet.cell(5, col, pair[0])
            sheet.cell(6, col, pair[1])
    path = Path("ledger.xlsx").resolve()
    wb.save(path)
    scope = dict(tenant_id="case", doc_id="ledger")
    engine.submit(ParseRequest(**scope, file_path=str(path)))
    run = engine.list_runs(**scope)[0]
    return dict(**scope, run_id=run.parse_run_id, source_sha256=sha256(path.read_bytes()).hexdigest())


def test_pinned_field_is_bound_to_original_scope_and_current_run(engine):
    scope = _publish(engine)
    item, = [e for e in iter_fields(engine, **scope) if e["field"] == "TSN (h)"]
    assert (item["raw_value"], item["unit"], item["sheet_name"], item["cell"]) == ("1200", "h", "Operations", "E6")
    query = dict(**scope, record_id=item["record_id"], field=item["field"])
    item["context"]["Serial"] = "altered by caller"
    assert read_field(engine, **query)["context"]["Serial"] == "DEMO"
    for key, value in (("tenant_id", "other"), ("doc_id", "wrong"), ("run_id", ""),
                       ("source_sha256", "0" * 64), ("record_id", "bogus"), ("field", "TSN")):
        with pytest.raises(ValueError):
            read_field(engine, **{**query, key: value})
    _publish(engine, 1208)
    with pytest.raises(ValueError, match="publication_rejected_stale"):
        read_field(engine, **query)


def test_form_merges_and_review_state(engine):
    with patch("parsecore.runtime.validate_run", return_value=ValidationReport(
        status=ValidationStatus.WARNING, reason="inspect original"
    )):
        scope = _publish(engine, form=True)
    with pytest.raises(ValueError, match="no_formal_publication"):
        list(iter_fields(engine, **scope))
    engine.publish_reviewed_run(doc_id="ledger", tenant_id="case", parse_run_id=scope["run_id"],
                                expected_generation=0, reviewer="test", reason="synthetic test")
    item, = [e for e in iter_fields(engine, **scope) if e["field"] == "Counters"]
    assert item["cell"] == "B10" and item["raw_value"] == "1200:30 FH, 711 FC"
    assert item["context"]["Serial"] == "DEMO" and item["context"]["Date"] == "09-APR-2019"
    assert "reviewed_warning" in item["quality_signal_codes"]

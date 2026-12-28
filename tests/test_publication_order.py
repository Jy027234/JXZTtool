"""Publication races and the formal baseline used by knowledge-unit diffs."""

from contextlib import chdir
from unittest.mock import patch

import pytest

from parsecore.api_payloads import _document_projection
from parsecore.bootstrap import build_runtime
from parsecore.models import ParseJobState, ParseRequest
from parsecore.publication import ValidationStatus
from parsecore.run_store import StalePublicationError
from parsecore.validation import ValidationReport
from tests.support import TemporaryWorkspace
from tests.test_run_publication_runtime import CONFIG
from tests.test_runtime import PDF_SAMPLE_CONFIG


def _request(workspace, name, paragraphs):
    return ParseRequest(
        doc_id="manual",
        file_path=str(workspace.create_docx(name, paragraphs)),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


@pytest.mark.parametrize("mode", ["inline", "queue-worker"])
def test_late_execution_cannot_replace_newer_publication_or_retry(mode):
    config = CONFIG.replace('execution_mode = "inline"', f'execution_mode = "{mode}"\nmax_attempts = 3')
    with TemporaryWorkspace(config) as workspace, chdir(workspace.root):
        slow = build_runtime(workspace.config_path)
        fast = build_runtime(workspace.config_path)
        old = slow.start(_request(workspace, "old.docx", ["Older manual"]))
        new = _request(workspace, "new.docx", ["Newer manual"])
        load = slow._load_blocks_for_request

        def finish_newer_first(request):
            fast.submit(new)
            return load(request)

        with patch.object(slow, "_load_blocks_for_request", side_effect=finish_newer_first):
            with pytest.raises(StalePublicationError, match="publication_generation moved"):
                slow.execute(job_id=old.job_id)

        snapshot = slow.get_document(doc_id="manual")
        assert snapshot["publication"]["publication_generation"] == 1
        contents = [block.content for block in snapshot["blocks"]]
        assert "Newer manual" in contents
        assert "Older manual" not in contents
        runs = slow.list_runs(doc_id="manual")
        assert len(runs) == 2
        assert all(run.expected_generation == 0 for run in runs)
        assert next(run for run in runs if run.job_id == old.job_id).publication_status == "unpublished"
        assert slow.job_store.get_job(job_id=old.job_id).state == ParseJobState.FAILED
        assert slow.claim_next_job() is None


def test_parent_merges_and_part_rerun_advance_the_same_parent_job():
    with TemporaryWorkspace(PDF_SAMPLE_CONFIG) as workspace, chdir(workspace.root):
        runtime = build_runtime(workspace.config_path)
        runtime.start(ParseRequest(
            doc_id="manual",
            file_path=str(workspace.create_pdf("manual.pdf", [["one"], ["two"]])),
            media_type="application/pdf",
            options={"profile": "large-pdf"},
        ))
        plan = runtime.start_pdf_part_jobs(doc_id="manual", target_pages_per_part=1)
        for part in reversed(plan["part_jobs"]):
            runtime.execute(job_id=part.job_id)
        first = runtime.get_document(doc_id="manual")
        rerun = runtime.rerun_pdf_part(doc_id="manual", part_id=plan["part_jobs"][0].doc_id)
        runtime.execute(job_id=rerun["job"].job_id)
        latest = runtime.get_document(doc_id="manual")
        assert first["job"].job_id == latest["job"].job_id == plan["parent_job"].job_id
        assert latest["publication"]["publication_generation"] > first["publication"]["publication_generation"]
        payload = _document_projection(latest, projection="structured")
        assert [page["text"] for page in payload["pages"]] == ["one", "two"]
        parts = latest["index_manifest"]["part_index"]["parts"]
        assert parts[0]["index_version"] == rerun["job"].job_id


@pytest.mark.parametrize("with_published", [True, False])
def test_diff_ignores_a_pending_review_even_when_its_index_is_live(with_published):
    with TemporaryWorkspace(CONFIG) as workspace, chdir(workspace.root):
        runtime = build_runtime(workspace.config_path)
        request = _request(workspace, "a.docx", ["Manual", "Check the pressure.", "Record the reading."])
        first = runtime.submit(request) if with_published else None
        warning = ValidationReport(status=ValidationStatus.WARNING, reason="review required")
        with patch("parsecore.runtime.validate_run", return_value=warning):
            pending = runtime.submit(_request(workspace, "b.docx", ["Confidential draft"]))
        assert pending.job.state == ParseJobState.DONE
        assert runtime.publication_state(doc_id="manual")["preview_run_id"]

        current = runtime.submit(request)
        snapshot = runtime.get_document(doc_id="manual")
        projection = _document_projection(snapshot, projection="ir")
        diff = projection["knowledge_unit_diff"]
        assert diff["current_parse_run_id"] == current.job.job_id
        assert diff["previous_parse_run_id"] == (first.job.job_id if first else "")
        assert diff["baseline"] is (not with_published)
        assert diff["complete"]
        if first:
            assert diff["counts"]["unchanged"] == len(projection["knowledge_units"]) > 1
            assert sum(diff["counts"].values()) == diff["counts"]["unchanged"]

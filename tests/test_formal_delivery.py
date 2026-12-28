"""Host-facing regressions for staged input and version-pinned reads."""

from contextlib import chdir
import json
from pathlib import Path
import time

import pytest
from starlette.testclient import TestClient

from parsecore.asgi import create_app
from parsecore.models import Block, BlockType
from parsecore.run_store import RunArtifacts, StalePublicationError
from parsecore.validation import validate_run
from tests.support import TemporaryWorkspace


@pytest.fixture
def client():
    config = (Path(__file__).resolve().parents[1] / "parsecore.toml").read_text(encoding="utf-8")
    with TemporaryWorkspace(config) as workspace, chdir(workspace.root), TestClient(
        create_app(workspace.config_path)
    ) as session:
        yield session


def _upload(client, data, *, immediate=False):
    upload = client.post(
        "/v1/parse/uploads", files={"file": ("Release.txt", data, "text/plain")},
        data={"doc_id": "release", "create_job": str(immediate).lower()},
    )
    upload.raise_for_status()
    result = upload.json()
    if not immediate:
        result = client.post("/v1/parse/jobs", json={
            "doc_id": "release", "file_path": result["parsecore_server_file_path"],
            "media_type": "text/plain", "options": {"profile": "auto"},
        }).raise_for_status().json()
    for _ in range(300):
        state = client.get("/v1/parse/jobs/" + result["job_id"]).json()["state"]
        if state in {"done", "failed"}:
            return state
        time.sleep(0.02)
    pytest.fail("staged job did not finish")


@pytest.mark.parametrize("immediate", [False, True])
def test_staging_names_do_not_change_diff_or_replace_real_text(client, immediate):
    url = "/v1/parse/documents/release?projection=ir"
    for _ in range(2):
        assert _upload(client, b"Keep this text.", immediate=immediate) == "done"
    before = client.get(url).json()
    diff = before["knowledge_unit_diff"]
    assert not diff["baseline"]
    assert diff["counts"]["unchanged"] == len(before["knowledge_units"]) == 2
    assert sum(diff["counts"].values()) == 2
    assert _upload(client, b"\xef\xbb\xbf \n\t\n ", immediate=immediate) == "failed"
    after = client.get(url).json()
    assert after["publication"] == before["publication"]
    assert after["blocks"] == before["blocks"]
    assert "Keep this text." in str(after["blocks"])


def test_real_heading_only_is_distinct_from_a_generated_file_title():
    block = Block("source-heading", "doc", BlockType.TITLE, "Chapter 1", {"page": 1})
    assert validate_run(blocks=[block], views={"pages": [{}]}).status.value == "passed"


def _publish(client, label):
    return client.app.state.runtime.publish_run(
        doc_id="ledger", job_id="job-" + label, source_version=label,
        artifacts=RunArtifacts(
            blocks=(Block("b", "ledger", BlockType.PARAGRAPH, label, {"page": 1}),),
            views={
                "pages": [{"page_number": 1, "text": label}],
                "records": [{"record_id": label + str(i), "page_start": 1} for i in range(2)],
            },
        ),
    )["parse_run_id"]


def test_records_and_exports_reject_stale_run_without_writing_a_package(client):
    url = "/v1/parse/documents/ledger"
    first = _publish(client, "A")
    page = client.get(url + "/records?limit=1").json()
    assert page["next_page"] == {"run_id": first, "offset": 1, "limit": 1}
    next_page = client.get(url + "/records", params=page["next_page"]).json()
    assert next_page["items"][0]["record_id"] == "A1"
    assert next_page["next_page"] is None
    export = client.get(url + "/exports", params={"dataset": "records", "run_id": first})
    assert export.headers["x-parsecore-run-id"] == first
    assert json.loads(export.text.splitlines()[0])["parse_run_id"] == "job-A"
    body = {"run_id": first, "include": ["records"]}
    package = client.post(url + "/export-jobs", json=body).json()
    assert package["publication"]["served_run_id"] == first
    second = _publish(client, "B")
    for response in (
        client.get(url + "/records", params=page["next_page"]),
        client.get(url, params={"projection": "structured", "run_id": first}),
        client.get(url + "/exports", params={"dataset": "records", "run_id": first}),
        client.get(url + "/exports", params={"dataset": "tables", "run_id": first}),
        client.post(url + "/export-jobs", json=body),
    ):
        assert response.status_code == 409
        assert response.json()["code"] == "publication_rejected_stale"
    assert len(list(Path("var/uploads/_exports").glob("exp_*"))) == 1
    assert client.get(package["download_endpoint"]).json()["publication"]["served_run_id"] == first
    assert client.get(url + "/records").json()["publication"]["served_run_id"] == second
    with pytest.raises(StalePublicationError):
        client.app.state.runtime.get_document_records_projection(doc_id="ledger", run_id=first)
    assert client.get(url + "/records?run_id=").status_code == 400
    assert client.post(url + "/export-jobs", json={"run_id": False}).status_code == 400

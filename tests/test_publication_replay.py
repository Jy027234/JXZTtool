"""Offline synthetic regression for the reviewed HTTP route and SQLite publisher."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir
from hashlib import sha256
from threading import Barrier
import pytest
from starlette.testclient import TestClient

from parsecore.asgi import create_app
from parsecore.evidence import read_pdf_header
from parsecore.models import Block, BlockType
from parsecore.run_store import RunArtifacts, StalePublicationError
from tests.support import TemporaryWorkspace
from tests.test_run_publication_runtime import CONFIG

URL = "/v1/parse/documents/synthetic"
SCOPE = dict(tenant_id="default", doc_id="synthetic")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("PARSECORE_DATABASE_URL", raising=False)
    with (
        TemporaryWorkspace(CONFIG) as ws,
        chdir(ws.root),
        TestClient(create_app(ws.config_path)) as session,
    ):
        yield session


def digest(label):
    return sha256(label.encode()).hexdigest()


def create(client, label, status="passed", generation=None):
    rt = client.app.state.runtime
    metadata = {
        "header_evidence": {"page": 1, "channels": [{"name": "native", "text": label}]}
    }
    manifest = dict(
        source_hash_status="verified",
        source_hash_algorithm="sha256",
        source_hash=digest(label),
    )
    artifacts = RunArtifacts(
        blocks=(
            Block("title", "synthetic", BlockType.TITLE, label, metadata),
            Block("body", "synthetic", BlockType.PARAGRAPH, label, {"page": 1}),
        ),
        views={
            "pages": [{"page_number": 1, "text": label}],
            "index_manifest": [manifest],
            "records": [
                {"record_id": label, "fields": {"value": label}, "page_start": 1}
            ],
        },
    )
    result = rt.publish_run(
        **SCOPE,
        job_id="job-" + label,
        source_version=digest(label),
        expected_generation=generation,
        validation_status=status,
        artifacts=artifacts,
    )
    assert result["published"] == (status == "passed"), result
    return result["parse_run_id"]


def post(client, rid, generation):
    body = dict(
        parse_run_id=rid, reviewer="synthetic-reviewer", reason="synthetic approval"
    )
    if generation is not None:
        body["publication_generation"] = generation
    return client.post(URL + "/publication/publish", json=body)


def state(client):
    return client.app.state.runtime.publication_state(**SCOPE)


def current(client, rid, label):
    return read_pdf_header(
        client.app.state.runtime, **SCOPE, run_id=rid, source_sha256=digest(label)
    )


def events(store):
    return [
        (e["event_type"], e["publication_generation"], e["parse_run_id"])
        for e in store.pending_publication_events()
        if e["event_type"] in ("run_published", "run_superseded")
    ]


@pytest.mark.parametrize("entry", ["http", "store"])
def test_superseded_with_fresh_generation(client, entry):
    store = client.app.state.runtime.run_store
    v1 = create(client, "V1")
    v2 = create(client, "V2")
    before = state(client)
    assert (before["active_run_id"], before["publication_generation"]) == (v2, 2)
    previous = events(store)
    if entry == "http":
        result = post(client, v1, 2)
        status, code = result.status_code, result.json().get("code")
    else:
        try:
            store.publish_run(
                parse_run_id=v1,
                expected_generation=2,
                expected_source_version=digest("V1"),
            )
            status, code = 200, None
        except StalePublicationError as exc:
            status, code = 409, exc.code
    after = state(client)
    served = client.get(URL + "/records").raise_for_status().json()

    assert (status, code) == (409, "publication_rejected_stale")
    assert (after["active_run_id"], after["publication_generation"]) == (v2, 2)
    assert served["items"][0]["record_id"] == "V2"
    assert events(store) == previous
    assert store.get_run(parse_run_id=v1).publication_status == "superseded"
    assert current(client, v2, "V2")["is_formal_version"]
    with pytest.raises(ValueError, match="publication_rejected_stale"):
        current(client, v1, "V1")


def test_old_event_retry_and_diagnostic_history(client):
    v1 = create(client, "V1")
    store = client.app.state.runtime.run_store
    assert current(client, v1, "V1")["is_formal_version"]
    event = next(
        e
        for e in store.pending_publication_events()
        if e["event_type"] == "run_published"
    )
    first = store.dispatch_pending_publication_events(
        handler=lambda e: e["event_id"] != event["event_id"]
    )
    assert first["failed_count"] == 1
    v2 = create(client, "V2")
    observed = []

    def retry(item):
        if item["event_id"] == event["event_id"]:
            observed.append(
                (
                    item["publication_generation"],
                    post(client, v1, 1).status_code,
                    post(client, v1, 2).status_code,
                    post(client, v1, None).status_code,
                )
            )
        return True

    assert (
        store.dispatch_pending_publication_events(handler=retry)["remaining_pending"]
        == 0
    )
    assert observed == [(1, 409, 409, 409)]
    assert store.get_run(parse_run_id=v1).source_version == digest("V1")
    assert client.get(URL + "/records", params={"run_id": v1}).status_code == 409
    assert client.get(URL + "/records", params={"run_id": v2}).status_code == 200
    assert store.restore_live_from_run(**SCOPE)["active_run_id"] == v2
    assert state(client)["publication_generation"] == 2
    assert current(client, v2, "V2")["is_formal_version"]


def test_reviewable_unpublished_and_failed_validation(client):
    v1 = create(client, "V1")
    pending = create(client, "preview", "needs_review", 1)
    assert state(client)["preview_run_id"] == pending
    with pytest.raises(ValueError, match="publication_rejected_stale"):
        current(client, pending, "preview")
    assert current(client, v1, "V1")["is_formal_version"]
    v2 = create(client, "V2")
    assert post(client, pending, 1).status_code == 409
    assert (
        client.post(
            URL + "/publication/publish",
            json={"parse_run_id": pending, "publication_generation": 2},
        ).status_code
        == 400
    )
    assert post(client, pending, 2).status_code == 200
    assert current(client, pending, "preview")["validation_status"] == "needs_review"
    store = client.app.state.runtime.run_store
    decision = next(
        e["payload"]["review"]
        for e in store.pending_publication_events()
        if e["event_type"] == "run_published" and e["parse_run_id"] == pending
    )
    assert (
        decision["reviewer"] == "synthetic-reviewer"
        and decision["reason"] == "synthetic approval"
    )
    assert post(client, v2, 3).status_code == 409
    assert post(client, pending, 3).status_code == 409
    for invalid in ("rejected", "error"):
        rid = create(client, invalid, invalid)
        assert post(client, rid, 3).status_code == 409
    assert state(client)["active_run_id"] == pending
    assert state(client)["publication_generation"] == 3


def test_withdrawn_is_terminal(client):
    rid = create(client, "V1")
    store = client.app.state.runtime.run_store
    # This checkout has no withdrawal command. Model the persisted end state only.
    with store._write_transaction() as conn:
        conn.execute(
            "UPDATE parse_runs SET publication_status='withdrawn' WHERE parse_run_id=?",
            (rid,),
        )
        conn.execute(
            "UPDATE document_publication SET publication_status='withdrawn', "
            "publication_generation=2 WHERE active_run_id=?",
            (rid,),
        )
    assert not state(client)["formal_version_available"]
    assert state(client)["consumer_signal"] == "withdrawn"
    with pytest.raises(ValueError, match="publication_rejected_stale"):
        current(client, rid, "V1")
    before = events(store)
    assert post(client, rid, 2).status_code == 409
    assert state(client)["consumer_signal"] == "withdrawn"
    assert before == events(store)


def test_verified_source_is_required(client):
    old = create(client, "old")
    fresh = create(client, "fresh")
    with pytest.raises(ValueError, match="publication_rejected_stale"):
        current(client, old, "old")
    for label in ("old", "incorrect"):
        with pytest.raises(ValueError, match="source_mismatch"):
            current(client, fresh, label)
    with pytest.raises(ValueError, match="invalid_source_sha256"):
        read_pdf_header(
            client.app.state.runtime, **SCOPE, run_id=fresh, source_sha256="bogus"
        )
    store = client.app.state.runtime.run_store
    pending = create(client, "review", "warning")
    with pytest.raises(StalePublicationError, match="source_version changed"):
        store.publish_run(
            parse_run_id=pending,
            expected_generation=2,
            expected_source_version=digest("old"),
            reviewed={"reason": "synthetic"},
        )
    assert current(client, fresh, "fresh")["publication_generation"] == 2


def test_same_generation_competition(client):
    first = create(client, "initial")
    pending = [create(client, name, "warning", 1) for name in ("A", "B")]
    barrier = Barrier(2)

    def publish(rid):
        barrier.wait(timeout=10)
        return rid, post(client, rid, 1).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = dict(pool.map(publish, pending))
    assert sorted(results.values()) == [200, 409]
    (winner,) = [rid for rid in pending if results[rid] == 200]
    assert state(client)["active_run_id"] == winner
    assert state(client)["publication_generation"] == 2
    assert post(client, first, 2).status_code == 409
    assert len(events(client.app.state.runtime.run_store)) == 3

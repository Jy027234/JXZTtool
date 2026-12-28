"""Synthetic host compatibility checks. No service or model required."""

from contextlib import chdir
import pytest
from starlette.testclient import TestClient
from parsecore.asgi import create_app
from parsecore.models import ParseRequest
from parsecore.worker import QueueWorker
from parsecore.run_store import run_store_for, SQLiteRunStore, StalePublicationError
from tests.support import TemporaryWorkspace
from tests.test_run_publication_runtime import CONFIG
from tests.test_publication_replay import (
    URL,
    SCOPE,
    post,
    state,
    events,
    create,
    current,
)
from tests.test_publication_replay import client as client


@pytest.mark.parametrize(
    "scheme", ["postgresql://invalid/db", "postgres://invalid/db", "memory://"]
)
def test_route_without_database_connection(scheme):
    assert run_store_for(scheme) is None


@pytest.mark.parametrize("generation", [None, 0, 1])
def test_duplicate_active_is_not_a_new_decision(client, generation):
    rt = client.app.state.runtime
    assert isinstance(rt.run_store, SQLiteRunStore)
    active = create(client, "original")
    prev = events(rt.run_store)
    response = post(client, active, generation)
    assert (
        response.status_code == 409
        and response.json()["code"] == "publication_rejected_stale"
    )
    with pytest.raises(StalePublicationError):
        rt.publish_reviewed_run(
            **SCOPE, parse_run_id=active, expected_generation=generation, reason="retry"
        )
    assert events(rt.run_store) == prev
    assert current(client, active, "original")["publication_generation"] == 1


@pytest.mark.parametrize("mode", ["inline", "queue-worker"])
def test_search_and_queue_after_replay(mode):
    config = CONFIG.replace('execution_mode = "inline"', f'execution_mode = "{mode}"')
    with (
        TemporaryWorkspace(config) as ws,
        chdir(ws.root),
        TestClient(create_app(ws.config_path)) as session,
    ):
        rt = session.app.state.runtime

        def publish(word):
            path = ws.create_docx(
                word + ".docx",
                ["Maintenance", "Check the " + word + " before starting."],
            )
            req = ParseRequest(
                **SCOPE,
                file_path=str(path),
                media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
            if mode == "inline":
                rt.submit(req)
            else:
                job = rt.start(req)
                outcome = QueueWorker(rt).run_once()
                assert (
                    outcome
                    and outcome.job.job_id == job.job_id
                    and outcome.job.state.value == "done"
                )
            return state(session)["active_run_id"]

        a, b = publish("amberprobe"), publish("violetprobe")
        assert a and b and a != b
        assert post(session, a, 2).status_code == 409
        for route in ("/search", "/structure-search", "/tasks/search"):
            stale = session.get(URL + route, params={"q": "amberprobe", "run_id": a})
            assert (
                stale.status_code == 409
                and stale.json()["code"] == "publication_rejected_stale"
            )
            result = session.get(URL + route, params={"q": "violetprobe", "run_id": b})
            assert result.status_code == 200, result.text[:160]
            body = result.json()
            assert body["publication"]["served_run_id"] == b
            assert "amberprobe" not in str(body["items"])
            if route == "/search":
                assert "violetprobe" in str(body["items"])
        assert QueueWorker(rt).run_once() is None

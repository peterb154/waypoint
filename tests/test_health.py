from fastapi.testclient import TestClient

import server


def test_health_reports_commit(monkeypatch):
    monkeypatch.setenv("GIT_SHA", "abc1234")
    r = TestClient(server.app).get("/api/health")
    assert r.json() == {"status": "ok", "commit": "abc1234"}


def test_deploy_endpoint_is_gone():
    # The static mount at "/" answers any unrouted POST with 405.
    assert TestClient(server.app).post("/api/deploy").status_code == 405

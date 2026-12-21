import os

import psycopg
import pytest
from fastapi.testclient import TestClient

import health
import server


def test_health_reports_commit(monkeypatch):
    monkeypatch.setenv("GIT_SHA", "abc1234")
    r = TestClient(server.app).get("/api/health")
    assert r.json() == {"status": "ok", "commit": "abc1234"}


def test_deploy_endpoint_is_gone():
    # The static mount at "/" answers any unrouted POST with 405.
    assert TestClient(server.app).post("/api/deploy").status_code == 405


def test_deep_names_missing_secrets_and_a_dead_db(monkeypatch):
    for name in health.REQUIRED_ENV:
        monkeypatch.setenv(name, "x")
    monkeypatch.delenv("GOOGLE_PLACES_API_KEY")
    monkeypatch.setattr(server.cache, "DSN", "postgresql://x:x@127.0.0.1:1/x")  # nothing on :1
    r = TestClient(server.app).get("/api/health?deep=1")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "down"
    assert body["checks"]["secrets"] == "down: missing GOOGLE_PLACES_API_KEY"
    assert body["checks"]["db"].startswith("down: ")


@pytest.mark.skipif(
    not os.environ.get("TEST_PG_DSN"), reason="needs TEST_PG_DSN (a scratch Postgres)"
)
def test_db_check_compares_applied_migrations(tmp_path):
    dsn = os.environ["TEST_PG_DSN"]
    (tmp_path / "001_a.sql").write_text("")
    (tmp_path / "002_b.sql").write_text("")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS schema_migrations")
        conn.execute("CREATE TABLE schema_migrations (filename TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO schema_migrations VALUES ('001_a.sql')")
    assert health.deep_checks(dsn, tmp_path)["db"] == "down: migrations not applied: 002_b.sql"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("INSERT INTO schema_migrations VALUES ('002_b.sql')")
    assert health.deep_checks(dsn, tmp_path)["db"] == "ok"

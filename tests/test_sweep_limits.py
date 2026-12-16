"""Pins the sweep spend limits from #19: request bounds, the per-job and queue
caps at enqueue, one estimate shared by preview and enqueue, and docs off."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import cache
import server


class _Conn:
    """Fake connection: the queue SELECT returns the given jobs, INSERTs are recorded."""

    def __init__(self, pending=()):
        self.pending = list(pending)
        self.inserts = []
        self.closed = False

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.closed = True
        return False

    def execute(self, sql, params=None):
        if sql.startswith("SELECT"):  # the queue cap must count exactly these statuses
            assert "WHERE status IN ('pending', 'running')" in sql
        if sql.startswith("INSERT"):
            self.inserts.append(params)

    def fetchall(self):
        return self.pending

    def fetchone(self):
        return [len(self.inserts)]

    def commit(self):
        pass

    def close(self):
        pass


def _towns(n):
    return [{"name": f"T{i}", "state": "KS", "geoid": str(i), "lat": 1, "lon": 2}
            for i in range(n)]


@pytest.fixture
def setup(monkeypatch):
    """Every circle holds `n_towns` uncached towns (2 scores each at $0.10)."""
    state = {"n_towns": 10, "conn": _Conn()}
    monkeypatch.setattr(server, "EST_USD_PER_SCORE", 0.10)
    monkeypatch.setattr(server, "MAX_JOB_USD", 25.0)
    monkeypatch.setattr(server, "MAX_QUEUE_USD", 50.0)
    monkeypatch.setattr(cache, "connect", lambda: state["conn"])
    monkeypatch.setattr(cache, "towns_within", lambda *a, **kw: _towns(state["n_towns"]))
    monkeypatch.setattr(cache, "get_cached", lambda *a, **kw: None)
    return state


client = TestClient(server.app)


def _post(radius=30, lat=39.0, lon=-98.0):
    return client.post("/api/sweep_jobs", json={"lat": lat, "lon": lon, "radius": radius})


@pytest.mark.parametrize("radius", [5, 2000])
def test_radius_out_of_bounds_is_422(setup, radius):
    assert _post(radius=radius).status_code == 422
    assert setup["conn"].inserts == []


@pytest.mark.parametrize("lat,lon", [(91, 0), (0, 181)])
def test_lat_lon_out_of_range_is_422(setup, lat, lon):
    assert _post(lat=lat, lon=lon).status_code == 422


def test_ordinary_sweep_is_queued(setup):
    r = _post(radius=30)
    assert r.status_code == 200
    assert setup["conn"].inserts == [[39.0, -98.0, 30]]


def test_job_over_cap_is_400_and_not_inserted(setup):
    setup["n_towns"] = 200   # 400 scores ≈ $40 > $25
    r = _post()
    assert r.status_code == 400
    assert r.json()["detail"]["est_usd"] == 40.0
    assert setup["conn"].inserts == []
    assert setup["conn"].closed


def test_queue_over_cap_is_400(setup):
    setup["n_towns"] = 100   # $20 per job: two pending ($40) + this one ($20) > $50
    setup["conn"] = _Conn(pending=[(1, 2, 30), (3, 4, 30)])
    r = _post()
    assert r.status_code == 400
    assert r.json()["detail"]["queued_usd"] == 40.0
    assert setup["conn"].inserts == []


def test_queue_under_cap_is_queued(setup):
    setup["n_towns"] = 100   # one pending ($20) + this one ($20) = $40 ≤ $50
    setup["conn"] = _Conn(pending=[(1, 2, 30)])
    assert _post().status_code == 200


def test_preview_and_enqueue_agree(setup):
    setup["n_towns"] = 130   # $26: just over the job cap
    est = client.get("/api/preview", params={"lat": 39, "lon": -98, "radius": 30}).json()
    r = _post()
    assert est["est_usd"] == r.json()["detail"]["est_usd"] == 26.0


@pytest.mark.parametrize("radius", [5, 2000])
def test_preview_radius_out_of_bounds_is_422(setup, radius):
    r = client.get("/api/preview", params={"lat": 39, "lon": -98, "radius": radius})
    assert r.status_code == 422


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_api_docs_are_off(path):
    assert client.get(path).status_code == 404

"""Minimal local server for the map: serves the UI, reads cached verdicts, and
runs area sweeps live (SSE). This is the seed of the deployable agent service —
the FastAPI /chat + tools + email get added on top for the LXC step.

    uv run uvicorn server:app --reload --port 8000
"""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import httpx
import psycopg
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

import area
import cache
import health as health_checks
import places
import tracks

load_dotenv(override=True)

# Every sweep scores a town in BOTH trip modes, so all map views (moto/couple/
# lunch) populate from one sweep. Cached (town, mode) pairs are skipped.
SWEEP_MODES = ("moto", "couple")

# Sibling camping-db service — proxied (below) so the map can pull camp spots
# same-origin without CORS. Override for local dev.
CAMPING_API_URL = os.environ.get("CAMPING_API_URL", "https://camping.epetersons.com").rstrip("/")

# Towns scored concurrently per job. score_town is I/O-bound (Places + Bedrock),
# so a small pool is a big speedup; kept modest to respect upstream rate limits.
SWEEP_CONCURRENCY = int(os.environ.get("SWEEP_CONCURRENCY", "5"))

# Rough Google Places cost of one (town, mode) score, for the sweep preview and
# the spend caps. 2 Nearby searches (USD_PER_SEARCH) + ~0-2 uncached Place
# Details. Measured 2026-10-07 on new ground, jobs 29-32 (40 towns × 2 modes): 161
# searches (≈ 4/town, so both modes ran) + 172 details ≈ $9.94 / 80 ≈ $0.125
# (issue #21). Re-tune from sweep_jobs' call counts (DEPLOY.md).
EST_USD_PER_SCORE = float(os.environ.get("EST_USD_PER_SCORE", "0.125"))
# List prices for the per-job cost log: Nearby Search Enterprise, Place Details
# Enterprise+Atmosphere (per call, before any monthly free tier). The logged
# figure can slightly undercount: a timed-out request that Google did process is
# retried and billed twice but counted once.
USD_PER_SEARCH = 0.035
USD_PER_DETAILS = 0.025

# How long the sweep worker waits after hitting the daily Places quota before
# trying the queue again (the cap resets at midnight Pacific).
QUOTA_PAUSE_S = int(os.environ.get("QUOTA_PAUSE_S", "3600"))

# Spend limits checked at enqueue (issue #19). The worker drains the queue
# forever, so these, not the UI slider, are what bound a sweep's bill.
MAX_JOB_USD = float(os.environ.get("MAX_JOB_USD", "25"))
MAX_QUEUE_USD = float(os.environ.get("MAX_QUEUE_USD", "50"))
# Sweep radius bounds: the same as the UI slider (web/index.html), enforced here.
MIN_RADIUS_MI, MAX_RADIUS_MI = 10, 60

# No /docs, /redoc or /openapi.json: nothing here needs a public API browser.
app = FastAPI(title="waypoint", docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/api/health")
def health(deep: bool = False):
    """Liveness + which commit is deployed (surfaced by the deploy pipeline).
    ?deep=1 also checks secrets and the DB schema (health.py), 503 if any is down."""
    commit = os.environ.get("GIT_SHA", "dev")
    if not deep:
        return {"status": "ok", "commit": commit}
    checks = health_checks.deep_checks(cache.DSN)
    ok = all(v == "ok" for v in checks.values())
    body = {"status": "ok" if ok else "down", "commit": commit, "checks": checks}
    return JSONResponse(body, status_code=200 if ok else 503)


_COLS = ("town, state, mode, lat, lon, total, band, scores, notes, best_lodging, food, "
         "reason, tip, evaluated_at")


@app.get("/api/verdicts")
def verdicts():
    """All cached verdicts with coords (feeds the map)."""
    conn = cache.connect()
    with conn.cursor() as cur:
        cur.execute(f"SELECT {_COLS} FROM town_verdicts WHERE lat IS NOT NULL")
        cols = [d.name for d in cur.description]
        rows = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
    conn.close()
    return rows


@app.get("/api/camps")
def camps(bbox: str, limit: int = 1000):
    """Proxy camp spots from the sibling camping-db (same-origin → no CORS).
    Degrades to [] on any upstream problem so the map layer just shows nothing
    rather than breaking."""
    try:
        resp = httpx.get(f"{CAMPING_API_URL}/api/camps",
                         params={"bbox": bbox, "limit": limit}, timeout=8.0)
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        print(f"[camps] upstream error: {type(e).__name__}: {str(e)[:100]}")
        return []


@app.get("/api/camps/{camp_id}")
def camp_detail(camp_id: int):
    """Proxy one camp's full detail. Returns {} on upstream trouble so the card
    can fall back to the sparse list data."""
    try:
        resp = httpx.get(f"{CAMPING_API_URL}/api/camps/{camp_id}", timeout=8.0)
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        print(f"[camps] detail error: {type(e).__name__}: {str(e)[:100]}")
        return {}


@app.post("/api/camps/{camp_id}/enrich")
def camp_enrich(camp_id: int):
    """Proxy the 'Ask Camper' LLM enrichment. Long timeout — a cache miss runs
    the agent (seconds). Returns an error marker (not 500) so the UI can say so.
    No refresh pass-through: camping-db's cache absorbs repeat clicks (#19)."""
    try:
        resp = httpx.post(f"{CAMPING_API_URL}/api/camps/{camp_id}/enrich", timeout=90.0)
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        print(f"[camps] enrich error: {type(e).__name__}: {str(e)[:100]}")
        return {"summary": None, "error": "Couldn't reach Camper right now."}


MAX_TRACK_UPLOAD = 16 * 1024 * 1024   # 16 MB


@app.post("/api/tracks")
async def import_track(request: Request, name: str = ""):
    """Parse an uploaded KML/KMZ/GPX (raw request body) into GeoJSON + a normalised
    GPX, and persist it as the current shared track (replacing any previous) so it
    shows on any browser/device. 400 on anything unparseable."""
    clen = request.headers.get("content-length", "")
    if clen.isdigit() and int(clen) > MAX_TRACK_UPLOAD:
        raise HTTPException(status_code=413, detail="file too large (max 16 MB)")
    data = await request.body()
    if len(data) > MAX_TRACK_UPLOAD:
        raise HTTPException(status_code=413, detail="file too large (max 16 MB)")
    try:
        geom = tracks.parse(data)
    except tracks.TrackError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:  # a weird file shouldn't 500 the whole service
        raise HTTPException(status_code=400,
                            detail=f"could not parse file: {type(e).__name__}") from e
    payload = {"name": name or None, "geojson": tracks.to_geojson(geom), "gpx": tracks.to_gpx(geom),
               "counts": tracks.counts(geom), "skipped": geom["skipped"]}
    conn = cache.connect()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM saved_tracks")   # keep one current shared track
        cur.execute("INSERT INTO saved_tracks (name, geojson, gpx, counts, skipped) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    [payload["name"], Jsonb(payload["geojson"]), payload["gpx"],
                     Jsonb(payload["counts"]), Jsonb(payload["skipped"])])
    conn.commit()
    conn.close()
    return payload


@app.get("/api/tracks")
def get_track():
    """The current shared saved track, or {} if none — restores the overlay on load."""
    conn = cache.connect()
    with conn.cursor() as cur:
        cur.execute("SELECT name, geojson, gpx, counts, skipped FROM saved_tracks "
                    "ORDER BY created_at DESC LIMIT 1")
        row = cur.fetchone()
    conn.close()
    if not row:
        return {}
    name, geojson, gpx, cnt, skipped = row
    return {"name": name, "geojson": geojson, "gpx": gpx,
            "counts": cnt, "skipped": skipped or []}


@app.delete("/api/tracks")
def clear_track():
    """Clear the shared saved track (the 'clear route' button)."""
    conn = cache.connect()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM saved_tracks")
        deleted = cur.rowcount
    conn.commit()
    conn.close()
    return {"deleted": deleted}


def _estimate(conn, lat, lon, radius):
    """(towns, to_score, est_usd) for a sweep circle. Both trip modes are scored,
    so `to_score` counts uncached (town, mode) pairs. `est_usd` is a rough Places
    bill (see EST_USD_PER_SCORE). Preview and enqueue both use this, so the number
    the UI shows is the number the caps enforce."""
    towns = cache.towns_within(conn, lat, lon, radius)
    to_score = sum(
        1 for t in towns for m in SWEEP_MODES
        if not cache.get_cached(conn, t["name"], t["state"], m)
    )
    return len(towns), to_score, round(to_score * EST_USD_PER_SCORE, 2)


@app.get("/api/preview")
def preview(lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180),
            radius: float = Query(ge=MIN_RADIUS_MI, le=MAX_RADIUS_MI)):
    """How many towns fall in the circle and what scoring them would cost, so a
    sweep's cost is known before enqueuing it."""
    with cache.connect() as conn:
        towns, to_score, est_usd = _estimate(conn, lat, lon, radius)
    return {"towns": towns, "to_score": to_score, "est_usd": est_usd}


class SweepReq(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    radius: float = Field(ge=MIN_RADIUS_MI, le=MAX_RADIUS_MI)


def _queued_usd(conn):
    """Estimated cost still ahead for pending + running jobs. Overlapping jobs
    count shared towns twice, which errs toward rejecting."""
    with conn.cursor() as cur:
        cur.execute("SELECT lat, lon, radius_mi FROM sweep_jobs "
                    "WHERE status IN ('pending', 'running')")
        jobs = cur.fetchall()
    return round(sum(_estimate(conn, *j)[2] for j in jobs), 2)


_JOB_COLS = ("id, lat, lon, radius_mi, mode, status, towns_total, towns_done, error, "
             "created_at, started_at, finished_at")


@app.post("/api/sweep_jobs")
def enqueue(req: SweepReq):
    """Queue an area to sweep. A background worker drains pending jobs FIFO.
    400 (nothing queued) if the job, or the queue with it, would cost too much.
    The check and the insert aren't atomic: fine for a single-user map, but two
    simultaneous enqueues can both pass the queue cap."""
    # psycopg's `with` commits on a clean exit, rolls back on a raise, and closes.
    with cache.connect() as conn:
        _, _, est_usd = _estimate(conn, req.lat, req.lon, req.radius)
        if est_usd > MAX_JOB_USD:
            raise HTTPException(status_code=400, detail={
                "error": f"sweep ≈ ${est_usd:.2f} is over the ${MAX_JOB_USD:.2f} per-job cap",
                "est_usd": est_usd, "max_job_usd": MAX_JOB_USD})
        queued_usd = _queued_usd(conn)
        if queued_usd + est_usd > MAX_QUEUE_USD:
            raise HTTPException(status_code=400, detail={
                "error": f"queue would be ≈ ${queued_usd + est_usd:.2f}, over the "
                         f"${MAX_QUEUE_USD:.2f} cap; wait for queued sweeps to finish",
                "est_usd": est_usd, "queued_usd": queued_usd, "max_queue_usd": MAX_QUEUE_USD})
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO sweep_jobs (lat, lon, radius_mi) VALUES (%s, %s, %s) RETURNING id",
                [req.lat, req.lon, req.radius],
            )
            job_id = cur.fetchone()[0]
    return {"id": job_id, "status": "pending"}


@app.get("/api/sweep_jobs")
def list_jobs():
    """Recent sweep jobs — feeds the backlog panel and the coverage layer."""
    conn = cache.connect()
    with conn.cursor() as cur:
        cur.execute(f"SELECT {_JOB_COLS} FROM sweep_jobs ORDER BY created_at DESC LIMIT 50")
        cols = [d.name for d in cur.description]
        rows = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
    conn.close()
    return rows


@app.delete("/api/sweep_jobs/{job_id}")
def cancel_job(job_id: int):
    """Drop a job that hasn't started yet (running/done are left alone)."""
    conn = cache.connect()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM sweep_jobs WHERE id = %s AND status = 'pending'", [job_id])
        deleted = cur.rowcount
    conn.commit()
    conn.close()
    return {"deleted": deleted}


@app.delete("/api/sweep_jobs")
def clear_jobs():
    """Clear the queue: drop every pending + finished (done/error) job. A job
    that's currently running is left alone to finish."""
    conn = cache.connect()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM sweep_jobs WHERE status <> 'running'")
        deleted = cur.rowcount
    conn.commit()
    conn.close()
    return {"deleted": deleted}


# ---- background sweep worker (one daemon thread; single uvicorn worker) ----

def _claim_next(conn):
    """Atomically grab the oldest pending job and mark it running."""
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE sweep_jobs SET status = 'running', started_at = now()
               WHERE id = (SELECT id FROM sweep_jobs WHERE status = 'pending'
                           ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
               RETURNING id, lat, lon, radius_mi"""
        )
        return cur.fetchone()


def _score_modes(t, modes, anchors):
    """Runs in a pool thread: score this town in each still-needed mode. Returns
    ([(mode, verdict), ...], error) — the modes that finished plus the exception
    that stopped the rest (or None), so a later mode's failure doesn't throw away
    an earlier mode's already-paid verdict. `anchors` is the area's town set for
    nearest-town venue attribution (no neighbour borrowing).
    Food + attractions don't depend on mode, so they're fetched once and shared."""
    out = []
    if not modes:
        return out, None
    try:
        shared = area.gather_shared(t["name"], t["lat"], t["lon"], anchors)
        for mode in modes:
            out.append((mode, area.score_town(t["name"], t["lat"], t["lon"], mode,
                                              anchors=anchors, shared=shared)))
    except Exception as e:  # handed back to _run_job, which logs or stops the job
        return out, e
    return out, None


def _run_job(conn, job_id, lat, lon, radius):
    towns = cache.towns_within(conn, lat, lon, radius)
    anchors = area.area_anchors(conn, lat, lon, radius)
    with conn.cursor() as cur:
        cur.execute("UPDATE sweep_jobs SET towns_total = %s WHERE id = %s", [len(towns), job_id])
    # Which modes each town still needs (cache check on the main thread, before the pool).
    work = [(t, [m for m in SWEEP_MODES if not cache.get_cached(conn, t["name"], t["state"], m)])
            for t in towns]
    # Score N towns concurrently (score_town is I/O-bound). Pool threads touch the
    # APIs plus the Place Details cache (its own short-lived connection per call);
    # they never use `conn` — verdict/job writes stay here on the main thread.
    done = 0
    scores = 0
    quota = None
    calls_before = places.CALLS.copy()
    try:
        with ThreadPoolExecutor(max_workers=SWEEP_CONCURRENCY) as ex:
            futs = {ex.submit(_score_modes, t, modes, anchors): t for t, modes in work}
            for fut in as_completed(futs):
                if fut.cancelled():
                    continue
                t = futs[fut]
                results, err = fut.result()
                # Store whatever finished — even after a quota hit, in-flight towns are paid for.
                for mode, r in results:
                    cache.store_verdict(conn, t["name"], t["state"], t["geoid"], mode,
                                        t["lat"], t["lon"], r)
                    scores += 1
                if isinstance(err, places.QuotaExhausted):
                    if quota is None:  # no point starting more towns today
                        quota = err
                        for f in futs:
                            f.cancel()
                    continue
                if err:  # transient Places/Bedrock errors shouldn't kill the job
                    print(f"[worker] job {job_id} {t['name']}, {t['state']}: "
                          f"{type(err).__name__}: {str(err)[:80]} — skipping")
                done += 1
                with conn.cursor() as cur:
                    cur.execute("UPDATE sweep_jobs SET towns_done = %s WHERE id = %s",
                                [done, job_id])
    finally:  # log the spend even if the job dies on an unexpected error
        calls = places.CALLS - calls_before
        usd = calls["search"] * USD_PER_SEARCH + calls["details"] * USD_PER_DETAILS
        print(f"[worker] job {job_id} places calls: search {calls['search']}, "
              f"details {calls['details']} (~${usd:.2f}), towns {done}/{len(towns)}")
        # Added, not set: a job parked on quota re-runs and its earlier calls were billed too.
        try:
            with conn.cursor() as cur:
                cur.execute("UPDATE sweep_jobs SET places_search = places_search + %s, "
                            "places_details = places_details + %s, scores = scores + %s "
                            "WHERE id = %s", [calls["search"], calls["details"], scores, job_id])
        except psycopg.Error as db_err:  # don't replace the job's own exception (e.g. quota)
            print(f"[worker] job {job_id}: couldn't record call counts: {db_err}")
    if quota:
        raise quota  # the worker loop parks the job until the quota resets
    with conn.cursor() as cur:
        cur.execute("UPDATE sweep_jobs SET status = 'done', error = NULL, finished_at = now() "
                    "WHERE id = %s", [job_id])


def _worker_loop():
    conn = cache.connect()
    conn.autocommit = True
    # A container restart (e.g. a deploy) kills the worker mid-job, stranding that
    # job as 'running' forever. With a single worker, anything 'running' at boot is
    # such an orphan — re-queue it. Re-scoring is cheap: cached towns are skipped.
    with conn.cursor() as cur:
        cur.execute("UPDATE sweep_jobs SET status = 'pending', started_at = NULL, "
                    "towns_done = 0 WHERE status = 'running'")
        if cur.rowcount:
            print(f"[worker] re-queued {cur.rowcount} orphaned running job(s)")
    while True:
        job = None
        try:
            job = _claim_next(conn)
            if not job:
                time.sleep(2)
                continue
            _run_job(conn, *job)
        except places.QuotaExhausted as e:
            # Out of Places quota for the day: put the job back in the queue (with the
            # reason, which the sweep queue shows) and pause, rather than failing it and
            # then every other queued job in turn. Over-quota 429s aren't billed.
            print(f"[worker] job {job[0]}: {e} — pausing {QUOTA_PAUSE_S}s")
            try:
                with conn.cursor() as cur:
                    cur.execute("UPDATE sweep_jobs SET status = 'pending', started_at = NULL, "
                                "towns_done = 0, error = %s WHERE id = %s",
                                [f"{e} Paused; retrying hourly.", job[0]])
            except Exception as db_err:  # same as below: never let bookkeeping kill the worker
                print(f"[worker] couldn't park job {job[0]}: {db_err}")
            time.sleep(QUOTA_PAUSE_S)
        except Exception as e:  # keep the worker alive across unexpected failures
            print(f"[worker] error: {type(e).__name__}: {e}")
            if job:
                try:
                    with conn.cursor() as cur:
                        cur.execute("UPDATE sweep_jobs SET status = 'error', error = %s, "
                                    "finished_at = now() WHERE id = %s", [str(e)[:200], job[0]])
                except Exception:
                    pass
            time.sleep(2)


@app.on_event("startup")
def _start_worker():
    threading.Thread(target=_worker_loop, name="sweep-worker", daemon=True).start()


# Static map UI at / (mounted last so /api/* and /sweep win).
app.mount("/", StaticFiles(directory="web", html=True), name="web")

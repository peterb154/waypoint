# Deploying waypoint

The app (**waypoint**, repo `peterb154/waypoint`) is deployed as a Docker Compose stack on a
Proxmox LXC.

- **Live:** https://waypoint.epetersons.com (map + `/api/*` + `/sweep`)
- **LXC:** CT 122 on Proxmox1, `192.168.0.34`, `/opt/waypoint`
- **Stack:** `db` (pgvector + PostGIS) · `postgrest` (:3001, read/tune API) · `agent` (FastAPI `server.py`, :8000)
- **Reachability:** Pi-hole A record → NPM (CT 103) → the LXC, Let's Encrypt cert (Route53 DNS-01)

## Auto-deploy

CT 122 polls GitHub: `waypoint-autodeploy.timer` runs `deploy/autodeploy.sh` on the LXC host
every 2 minutes. If `origin/main` moved since the last successful deploy
(`/var/lib/waypoint-deployed`), it fast-forwards and runs `docker compose up -d --build` with
`GIT_SHA` set. It runs on the host, so the rebuild can't kill it. No webhook, no deploy
endpoint. `GET /api/health` reports the deployed commit.

Manual deploy, or to skip the 2-minute wait:

```bash
ssh root@proxmox.epetersons.com 'pct exec 122 -- systemctl start waypoint-autodeploy'
ssh root@proxmox.epetersons.com 'pct exec 122 -- journalctl -u waypoint-autodeploy -n 50'
```

Start the unit rather than running the script: systemd waits for a timer run that's already
going, logs to the journal, and alerts if it fails. `bootstrap-lxc.sh` installs the units on
fresh LXCs; after that, unit changes in `deploy/` are copied to `/etc/systemd/system/` by hand.

## Secrets (`/opt/waypoint/.env`, chmod 600, not in git)

`AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY` (IAM user
`waypoint-epetersons-com`, `bedrock:InvokeModel` only), `AWS_REGION`, `STRANDS_PG_MODEL_ID`,
`GOOGLE_PLACES_API_KEY` (IP-locked to the house WAN — the LXC egresses that IP).
`STRANDS_PG_DSN` is set by docker-compose.

## Spend limits

- **In the app:** a sweep is refused at enqueue (400) if its estimate is over `MAX_JOB_USD`
  (default $25), or if it would push the pending + running queue over `MAX_QUEUE_USD`
  (default $50). The radius must be 10–60 mi. Set either variable in `.env` to change it.
- **GCP backstop** (console → Places API (New) → Quotas, project `motel-db`): per-day caps
  on SearchNearbyRequest and GetPlaceRequest. Past them, Places returns 429 and the worker
  parks the job until the next day. Set to 100 / 280 (about $10/day) after the $639 day in
  #7, then raised to **250 / 400 (about $19/day) on 2026-10-07**. Those are the last known
  values; this can't be checked from the CLI, so confirm in the console after any change.
- **Re-tuning the estimate:** the caps use `EST_USD_PER_SCORE` (default $0.125, measured
  2026-10-07). Each job records its real Places calls, so after a few sweeps check the
  actual figure (list prices, before the free tier) and set the default or `.env` to match:

  ```sh
  docker compose exec -T db psql -U strands -d strands -c "
    SELECT sum(scores) AS scores,
           round(sum(places_search * 0.035 + places_details * 0.025)
                 / nullif(sum(scores), 0), 3) AS usd_per_score
    FROM sweep_jobs WHERE created_at > now() - interval '30 days'"
  ```

  The prices are `USD_PER_SEARCH` / `USD_PER_DETAILS` in `server.py`. A job cut off by a
  container restart (a deploy) never records the calls it made before the restart, so the
  figure runs low if you merge to main while a sweep is running. Don't.

## Data

Migrations (`migrations/*.sql`) and the 32k-town Census reference load run automatically on
container start (`entrypoint.sh` → `scripts/migrate.py` + `scripts/ingest_towns.py`). The
verdict cache is the LXC's own; migrate a local cache with
`pg_dump --data-only --table=town_verdicts` → `psql` on the LXC.

## DNS gotcha (LXC-only, not in the repo)

The LAN advertises IPv6 with no working route, so Docker tried IPv6 and failed. Fixed on the
LXC: IPv6 disabled, a local `dnsmasq` with `filter-AAAA` + reliable upstreams, and Docker's
container DNS pointed at the docker0 gateway (`172.17.0.1`). Needed if the container is ever
rebuilt from a fresh template.

## Rebuild from scratch

`pct create` (Ubuntu 22.04, `nesting=1,keyctl=1`) → clone into `/opt/waypoint` →
`bash bootstrap-lxc.sh` → apply the DNS gotcha above → `cp .env.example .env` and fill →
`docker compose up -d --build`.

"""GET /api/health?deep=1: what a rebuild can break (home-ops ADDING-A-SERVICE §3, #166).

Read-only, and nothing outside the box is called (no Places, no Bedrock):
  secrets: the keys in .env are set (Bedrock keys, the Places key)
  db:      Postgres answers, and every migration in the image is applied
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import psycopg

REQUIRED_ENV = ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "GOOGLE_PLACES_API_KEY"]
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
TIMEOUT_S = 3


def _secrets() -> None:
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        raise RuntimeError(f"missing {', '.join(missing)}")


def _db(dsn: str, migrations_dir: Path) -> None:
    expected = {p.name for p in migrations_dir.glob("*.sql")}  # what scripts/migrate.py applies
    with psycopg.connect(
        dsn, connect_timeout=TIMEOUT_S, options=f"-c statement_timeout={TIMEOUT_S * 1000}"
    ) as conn:
        conn.read_only = True
        rows = conn.execute("SELECT filename FROM schema_migrations").fetchall()
    missing = sorted(expected - {r[0] for r in rows})
    if missing:
        raise RuntimeError(f"migrations not applied: {', '.join(missing)}")


def _run(check: Callable[[], None]) -> str:
    try:
        check()
        return "ok"
    except Exception as exc:  # a health check reports every failure; it never raises
        return f"down: {exc}"


def deep_checks(dsn: str, migrations_dir: Path = MIGRATIONS_DIR) -> dict[str, str]:
    return {
        "secrets": _run(_secrets),
        "db": _run(lambda: _db(dsn, migrations_dir)),
    }

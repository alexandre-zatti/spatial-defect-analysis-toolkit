"""Connections, crash detection and table rebuilding (psycopg 3).

Hosts: the pinned server is 127.0.0.1 (the matcher shares its network namespace); before-fix
and fix are reached by compose service name (SCC_BEFORE_HOST, SCC_FIX_HOST).
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Optional

import psycopg

HOSTS = {
    "pinned": os.environ.get("SCC_PINNED_HOST", "127.0.0.1"),
    "before": os.environ.get("SCC_BEFORE_HOST", "before"),
    "fix": os.environ.get("SCC_FIX_HOST", "fix"),
}
USER, PASSWORD = "postgres", os.environ.get("PGPASSWORD", "postgis")
WORK_DB = "nyc"           # the database name Spatter's unchanged Executor connects to
REPLAY_TIMEOUT_MS = 120_000
SQL_FILE = Path(__file__).with_name("remove_empty.sql")


def connect(target: str, dbname: str = WORK_DB, timeout_ms: Optional[int] = None):
    conn = psycopg.connect(host=HOSTS[target], port=5432, user=USER, password=PASSWORD,
                           dbname=dbname, autocommit=True, connect_timeout=10)
    if timeout_ms:
        conn.execute(f"SET statement_timeout = {int(timeout_ms)}")
    return conn


def is_crash(exc: BaseException, conn) -> bool:
    """The server terminated our connection abnormally (backend crash), as opposed to an SQL
    error. Spatter's own test is `'abnormally' in str(e)`; the broken-connection test covers the
    same event when libpq words it differently."""
    msg = str(exc)
    if "abnormally" in msg or "server closed the connection unexpectedly" in msg:
        return True
    return isinstance(exc, psycopg.OperationalError) and (conn.closed or conn.broken)


def wait_ready(target: str, limit_s: float = 300.0) -> float:
    """Wait until the server accepts connections and is out of crash recovery."""
    t0 = time.monotonic()
    time.sleep(0.5)
    while time.monotonic() - t0 < limit_s:
        try:
            with psycopg.connect(host=HOSTS[target], port=5432, user=USER, password=PASSWORD,
                                 dbname="postgres", autocommit=True, connect_timeout=5) as c:
                if c.execute("SELECT pg_is_in_recovery()").fetchone()[0] is False:
                    c.execute("SELECT 1")
                    return time.monotonic() - t0
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.0)
    raise RuntimeError(f"{target}: server not ready after {limit_s:.0f} s")


def ensure_work_db(target: str) -> None:
    """Create database nyc with PostGIS and the EMPTY-removal functions (idempotent)."""
    wait_ready(target)
    with connect(target, "postgres") as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (WORK_DB,)).fetchone():
            c.execute(f"CREATE DATABASE {WORK_DB}")
    with connect(target) as c:
        c.execute("CREATE EXTENSION IF NOT EXISTS postgis")
        c.execute(SQL_FILE.read_text(encoding="utf-8"))
    with connect(target, "postgres") as c:
        c.execute("CREATE EXTENSION IF NOT EXISTS postgis")
        c.execute(SQL_FILE.read_text(encoding="utf-8"))


def version(target: str) -> str:
    with connect(target) as c:
        return c.execute("SELECT postgis_full_version()").fetchone()[0]


def rebuild(target: str, t0: list[tuple], t1: list[tuple], index_types: dict) -> None:
    """Create t0 and t1 (id int, geom geometry, valid boolean) from (id, valid, hexewkb) rows,
    in CSV order, plus the index type the seed's result log shows (Spatter's IndexCreator)."""
    with connect(target) as c:
        for name, rows in (("t0", t0), ("t1", t1)):
            c.execute(f"DROP TABLE IF EXISTS {name}")
            c.execute(f"CREATE TABLE {name} (id int, geom geometry, valid boolean)")
            if index_types.get(name):
                c.execute(f"CREATE INDEX {name}_idx ON {name} USING {index_types[name]} (geom)")
            with c.cursor() as cur:
                cur.executemany(
                    f"INSERT INTO {name} (id, geom, valid) VALUES "
                    f"(%s, CASE WHEN %s::text IS NULL THEN NULL ELSE %s::text::geometry END, %s)",
                    [(i, h, h, v) for i, v, h in rows])
            n = c.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
            if n != len(rows):
                raise RuntimeError(f"{target}.{name}: {n} rows loaded, {len(rows)} expected")
            # the loaded bytes must be the dumped bytes (fresh table: ctid order = insert order)
            got = [r[0] for r in c.execute(
                f"SELECT upper(encode(ST_AsEWKB(geom), 'hex')) FROM {name} ORDER BY ctid")]
            want = [h.upper() if h else None for _, _, h in rows]
            if got != want:
                raise RuntimeError(f"{target}.{name}: loaded EWKB differs from the dump")


def run_session(target: str, sql: str, seqscan_off: bool, fetch: bool = True,
                timeout_ms: int = REPLAY_TIMEOUT_MS, rollback: bool = False) -> dict:
    """Run `sql` (one or more ';'-separated statements, split as Spatter's ExecuteUpdate does)
    in a fresh session. Returns {ok, rows, error, crash, message, recovery_s}."""
    out = {"ok": False, "rows": None, "error": None, "crash": False, "message": None,
           "recovery_s": None}
    conn = connect(target, timeout_ms=timeout_ms)
    try:
        if seqscan_off:
            conn.execute("SET enable_seqscan = false")
        stmts = [s for s in sql.split(";") if s.strip()] if rollback else [sql]
        if rollback:
            conn.execute("BEGIN")
        rows = None
        for s in stmts:
            cur = conn.execute(s)
            rows = cur.fetchall() if (fetch and cur.description is not None) else None
        if rollback:
            conn.execute("ROLLBACK")
        out.update(ok=True, rows=rows)
    except Exception as exc:  # noqa: BLE001
        out["message"] = str(exc).strip()[:1500]
        if is_crash(exc, conn):
            out["crash"] = True
            out["error"] = "crash"
            out["recovery_s"] = round(wait_ready(target), 2)
        else:
            out["error"] = type(exc).__name__
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return out

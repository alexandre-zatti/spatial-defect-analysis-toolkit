"""Server access for the ledger rules (psycopg 3).

Targets: "pinned" (postgis/postgis:18-3.6 at the pinned digest), "before"
(tavs-geos:before-fc3eca90) and "fix" (tavs-geos:fix-2c8e04fa), with the server flags of
X/compose.yaml. The runner shares the pinned server's network namespace (pinned is
127.0.0.1); before and fix are reached by compose service name. Every call that may crash
runs in a fresh session; after a crash the server's recovery is awaited before the next call.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import psycopg

HOSTS = {
    "pinned": os.environ.get("SCC_PINNED_HOST", "127.0.0.1"),
    "before": os.environ.get("SCC_BEFORE_HOST", "before"),
    "fix": os.environ.get("SCC_FIX_HOST", "fix"),
}
USER, PASSWORD = "postgres", os.environ.get("PGPASSWORD", "postgis")
DB = "ledger"
TIMEOUT_MS = int(os.environ.get("SCC_TIMEOUT_MS", "60000"))
HERE = Path(__file__).resolve().parent
SQL_FILES = [HERE / "remove_empty.sql", HERE / "rules.sql"]


def connect(target: str, dbname: str = DB):
    conn = psycopg.connect(host=HOSTS[target], port=5432, user=USER, password=PASSWORD,
                           dbname=dbname, autocommit=True, connect_timeout=15)
    conn.execute(f"SET statement_timeout = {TIMEOUT_MS}")
    return conn


def is_crash(exc: BaseException, conn) -> bool:
    """Backend terminated abnormally (as scc_match.pg.is_crash), not an SQL error."""
    msg = str(exc)
    if "abnormally" in msg or "server closed the connection unexpectedly" in msg:
        return True
    return isinstance(exc, psycopg.OperationalError) and conn is not None and (
        conn.closed or conn.broken)


def wait_ready(target: str, limit_s: float = 300.0) -> float:
    t0 = time.monotonic()
    time.sleep(0.3)
    while time.monotonic() - t0 < limit_s:
        try:
            with psycopg.connect(host=HOSTS[target], port=5432, user=USER, password=PASSWORD,
                                 dbname="postgres", autocommit=True, connect_timeout=5) as c:
                if c.execute("SELECT pg_is_in_recovery()").fetchone()[0] is False:
                    return round(time.monotonic() - t0, 2)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.3)
    raise RuntimeError(f"{target}: server not ready after {limit_s:.0f} s")


def setup(target: str) -> str:
    """Create database `ledger` with PostGIS and the rule functions (idempotent)."""
    wait_ready(target)
    with psycopg.connect(host=HOSTS[target], port=5432, user=USER, password=PASSWORD,
                         dbname="postgres", autocommit=True) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DB,)).fetchone():
            c.execute(f"CREATE DATABASE {DB}")
    with connect(target) as c:
        c.execute("CREATE EXTENSION IF NOT EXISTS postgis")
        for f in SQL_FILES:
            c.execute(f.read_text(encoding="utf-8"))
        return c.execute("SELECT postgis_full_version()").fetchone()[0]


def call(target: str, sql: str, params=None, fetch: str = "one") -> dict:
    """One statement in a fresh session. {ok, value, crash, error, message, recovery_s}."""
    out = {"ok": False, "value": None, "crash": False, "error": None, "message": None}
    conn = None
    try:
        conn = connect(target)
        cur = conn.execute(sql, params)
        if fetch == "one":
            row = cur.fetchone()
            out["value"] = list(row) if row is not None else None
        elif fetch == "all":
            out["value"] = [list(r) for r in cur.fetchall()]
        out["ok"] = True
    except Exception as exc:  # noqa: BLE001
        out["message"] = str(exc).strip()[:500]
        if is_crash(exc, conn):
            out["crash"] = True
            out["error"] = "crash"
            out["recovery_s"] = wait_ready(target)
        else:
            out["error"] = type(exc).__name__
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:  # noqa: BLE001
            pass
    return out


class Session:
    """Several non-crash statements in one session on one target (rules B, V1, O1, O2, N2,
    N1). A crash or SQL error raises StepError, which the rule reports as rule-error."""

    def __init__(self, target: str = "pinned"):
        self.target, self.conn = target, None

    def __enter__(self):
        self.conn = connect(self.target)
        return self

    def __exit__(self, *exc):
        try:
            self.conn.close()
        except Exception:  # noqa: BLE001
            pass
        return False

    def one(self, sql: str, params=None, step: str = ""):
        try:
            return self.conn.execute(sql, params).fetchone()
        except Exception as exc:  # noqa: BLE001
            crash = is_crash(exc, self.conn)
            rec = wait_ready(self.target) if crash else None
            if not crash:
                try:
                    self.conn.close()
                except Exception:  # noqa: BLE001
                    pass
            self.conn = connect(self.target)
            raise StepError(step, "crash" if crash else type(exc).__name__,
                            str(exc).strip()[:400], rec) from None


class StepError(Exception):
    def __init__(self, step, kind, message, recovery_s=None):
        super().__init__(f"{step}: {kind}: {message}")
        self.step, self.kind, self.message, self.recovery_s = step, kind, message, recovery_s

    def as_dict(self):
        return {"step": self.step, "kind": self.kind, "message": self.message,
                "recovery_s": self.recovery_s}

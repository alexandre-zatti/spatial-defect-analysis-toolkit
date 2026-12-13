"""Unit check of the result-log model and record linking (stdlib only; no database).

A hand-written log in Spatter's format: session flag set, a GIST index, an allow-listed error
(Spatter reconnects, so the flag is lost), the flag set again, a query pair whose query1
crashes (crash record + crash-induced discrepancy), then a pair with a plain discrepancy and
the queries Spatter's IsKownIssue logs after it.
usage: python -I -m scc_match.unit_seedio   (from the match folder)
"""
from __future__ import annotations

import sys

from . import seedio

Q = ("SELECT COUNT(*)          FROM {t} As a1          JOIN {t} As a2 ON ST_{p}(a1.geom, a2.geom)"
     "          WHERE  a1.valid = True and a2.valid = True and a1.id <> a2.id;")
LOG = "\n".join([
    '-- {"name": "single-run", "seed": 7}',
    "SET enable_seqscan = false;", "-- 0.1", "-- SET",
    "CREATE INDEX t0_idx ON t0 USING GIST (geom);", "-- 0.1", "-- CREATE INDEX",
    "CREATE INDEX t1_idx ON t1 USING HASH (geom);", "-- 0.1", "-- CREATE INDEX",
    "INSERT INTO t0 (id, geom)         SELECT 5, ST_SetPoint(t0.geom, 0, 'POINT(-1 1)')"
    "          FROM t0         WHERE t0.id = 3;", "-- 0.2",           # allow-listed error
    Q.format(t="t0", p="Touches"), "-- [(0,)]", "-- 0.1",              # seqscan now on
    "SET enable_seqscan = false;", "-- 0.1", "-- SET",                 # (patch restore form)
    Q.format(t="t0", p="Intersects"), "-- ExecuteSelect check_recovery_status end",
    Q.format(t="t1", p="Intersects"), "-- [(4,)]", "-- 0.1",
    "-- Error in geometry relations: None, [(4,)].",
    "SELECT a1.id, a2.id FROM t0 As a1 JOIN t0 As a2 ON ST_Intersects(a1.geom, a2.geom) "
    "WHERE a1.valid = True ORDER BY a1.id, a2.id;", "-- 0.1",          # error -> reconnect
    Q.format(t="t1", p="Contains"), "-- [(3,)]", "-- 0.1",
    Q.format(t="t0", p="Contains"), "-- [(2,)]", "-- 0.1",
    "-- Error in geometry relations: [(3,)], [(2,)].",
    "SELECT a1.id, a2.id FROM t1 As a1 JOIN t1 As a2 ON ST_Contains(a1.geom, a2.geom) "
    "ORDER BY a1.id, a2.id;", "-- [(0, 3)]", "-- 0.1",
])


def main() -> int:
    log = seedio.parse_log(LOG)
    seed = {"records": [
        {"record": "2026-11-07-10:00:00-crash-0", "kind": "crash", "induce": 0,
         "json": {"t0_queries": "", "crash": Q.format(t="t0", p="Intersects").replace(
             "          ", "\n        ")}},
        {"record": "2026-11-07-10:00:00-1", "kind": "discrepancy", "induce": 1,
         "json": {"query1": Q.format(t="t0", p="Intersects"), "res1": "None",
                  "query2": Q.format(t="t1", p="Intersects"), "res2": "[(4,)]"}},
        {"record": "2026-11-07-10:00:01-2", "kind": "discrepancy", "induce": 2,
         "json": {"query1": Q.format(t="t1", p="Contains"), "res1": "[(3,)]",
                  "query2": Q.format(t="t0", p="Contains"), "res2": "[(2,)]"}},
    ]}
    seedio.link(seed, log)
    st = log["statements"]
    c, d1, d2 = seed["records"]
    checks = {
        "config seed": log["config"] == {"name": "single-run", "seed": 7},
        "index types": log["index_types"] == {"t0": "GIST", "t1": "HASH"},
        "insert errors": seedio.insert_errors(st) == ["Line has no points",
                                                      "First argument must be a LINESTRING"],
        "allow-listed error clears the flag": st[3]["outcome"] == "error"
                                               and st[4]["seqscan_off_before"] is False,
        "crash linked": c.get("stmt", {}).get("i") == 6 and "link_error" not in c,
        "crash replay flag": c["stmt"]["seqscan_off_before"] is True,
        "crash-induced": d1.get("crashed") == [6] and d1.get("attributed_to") == [c["record"]],
        "query2 after crash runs with the flag lost": d1["q2_stmt"]["seqscan_off_before"] is False,
        "plain discrepancy": d2.get("crashed") == [] and "link_error" not in d2,
        "known-issue session flag after query2": d2["q2_stmt"]["seqscan_off_after"] is False,
    }
    for k, v in checks.items():
        print(f"{'ok  ' if v else 'FAIL'} {k}")
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())

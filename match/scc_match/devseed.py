"""Development check of rule A: build one synthetic seed folder in the input contract format
from X's family-A reproducer (findings/A-relateng-crash-empty-polygon/reproduce.sql), with a
crash record naming a query of Spatter's shape over t0.

t0 (Spatter's insert form, SRID 0):
  0  GEOMETRYCOLLECTION (POLYGON EMPTY, POLYGON ((0 0, 1 0, 0 1, 0 0)),
                         POLYGON ((0 0, -1 0, 0 -1, 0 0)))     (the reproducer's collection)
  1  POINT (0 0)                                                (the reproducer's point)
  2  POLYGON ((50 50, 60 50, 50 60, 50 50))                     (filler, disjoint)
t1 = ST_ForceCollection(t0), validity copied from t0 (Spatter's ForceCollection oracle).
Index GIST on both tables, enable_seqscan = false, as Spatter's session sets.

The query pair (Spatter's RandomQueryGenerator text, predicate Intersects, inner join) is run
once on the pinned server over these tables to write the log as Spatter would have: a statement
that crashes gets "-- ExecuteSelect check_recovery_status end" and a crash record; if the two
results differ, a discrepancy record and its note are written too.

usage: python -m scc_match.devseed --out /data/devcheck-rule-a/seed-dev
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import tarfile
import time
from pathlib import Path

from . import pg

ROWS = [
    (0, "GEOMETRYCOLLECTION(POLYGON EMPTY,POLYGON((0 0,1 0,0 1,0 0)),"
        "POLYGON((0 0,-1 0,0 -1,0 0)))"),
    (1, "POINT(0 0)"),
    (2, "POLYGON((50 50,60 50,50 60,50 50))"),
]
PRED = "Intersects"
# --family B (smoke test of the B path only, not a control): X's family-B finding 072283bc43b2
# (prepared Contains, point on the border plus POLYGON EMPTY) with fillers inside the
# triangle (two filler lines; points would take PostGIS's point-in-polygon shortcut and never
# reach the prepared-geometry cache), inserted before the collection so the triangle repeats
# in the join.
ROWS_B = [
    (0, "POLYGON((427915 711408,427883 711359,427936 711350,427915 711408))"),
    (1, "LINESTRING(427905 711370,427915 711365)"),
    (2, "LINESTRING(427910 711380,427920 711370)"),
    (3, "GEOMETRYCOLLECTION(POLYGON EMPTY,POINT(427915 711408))"),
]


def spatter_query(t: str, pred: str = PRED) -> str:
    # RandomQueryGenerator.createBoolPrediction, JOINTYPE.INNERJOIN, verbatim layout
    return f'''SELECT COUNT(*)
        FROM {t} As a1
        JOIN {t} As a2 ON ''' + f"ST_{pred}(a1.geom, a2.geom)" + '''
        WHERE ''' + " a1.valid = True and a2.valid = True and a1.id <> a2.id" + ";"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--family", choices=["A", "B"], default="A")
    ap.add_argument("--force-discrepancy-record", action="store_true",
                    help="code-path smoke only: write the discrepancy record even when the two "
                         "results are equal (marked in summary.json)")
    args = ap.parse_args(argv)
    rows_, pred = (ROWS, PRED) if args.family == "A" else (ROWS_B, "Contains")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    pg.ensure_work_db("pinned")
    with pg.connect("pinned") as c:
        t0 = [(i,) + c.execute("SELECT ST_IsValid(g), encode(ST_AsEWKB(g), 'hex') FROM "
                               "(SELECT ST_GeomFromText(%s, 0) g) x", (w,)).fetchone()
              for i, w in rows_]
        t1 = [(i, v, c.execute("SELECT encode(ST_AsEWKB(ST_ForceCollection(%s::geometry)), "
                               "'hex')", (h,)).fetchone()[0]) for i, v, h in t0]
    for name, rows in (("t0", t0), ("t1", t1)):
        with (out / f"{name}.csv").open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["id", "valid", "hexewkb"])
            for i, v, h in rows:
                w.writerow([i, "t" if v else "f", h])
    idx = {"t0": "GIST", "t1": "GIST"}
    pg.rebuild("pinned", [(i, v, h) for i, v, h in t0], [(i, v, h) for i, v, h in t1], idx)

    setup = ["SET enable_seqscan = false;", "DROP TABLE IF EXISTS t0; ",
             "CREATE TABLE t0 (id int, geom geometry, valid boolean);",
             "CREATE INDEX t0_idx ON t0 USING GIST (geom);", "DROP TABLE IF EXISTS t1; ",
             "CREATE TABLE t1 (id int, geom geometry, valid boolean);",
             "CREATE INDEX t1_idx ON t1 USING GIST (geom);"]
    log = ['-- {"name": "single-run", "geometry_number": 3, "smart_generator_on": true, '
           '"transformation_on": true, "unit_coverage_on": false, "seed": -1, '
           '"note": "synthetic rule-A development seed (scc_match.devseed)"}']
    for s in setup:
        log += [s.strip(), "-- 0.1", "-- " + " ".join(s.split()[:2]).rstrip(";").upper()
                if not s.startswith("SET") else "-- SET"]
    inserts = [f"INSERT INTO t0 (id, geom) VALUES ({i},ST_GeomFromText('{w}',0));"
               for i, w in rows_]
    for s in inserts:
        log += [s, "-- INSERT 0 1", "-- 0.4"]
    tail = ["UPDATE t0 SET valid = ST_IsValid(geom);", "INSERT INTO t1 (id, geom) SELECT id, "
            "geom FROM t0;", "UPDATE t1 SET geom = ST_ForceCollection(geom);",
            "UPDATE t1 SET valid = t0.valid FROM t0 WHERE t1.id = t0.id;"]
    log += [tail[0], f"-- UPDATE {len(rows_)}", "-- 0.3", tail[1], f"-- INSERT 0 {len(rows_)}",
            "-- 0.3", tail[2], f"-- UPDATE {len(rows_)}", "-- 0.3", tail[3],
            f"-- UPDATE {len(rows_)}", "-- 0.3"]
    t0_queries = setup + inserts + tail
    q1, q2 = spatter_query("t0", pred), spatter_query("t1", pred)
    records, induce = [], 0
    stamp = time.strftime("%Y-%m-%d-%H:%M:%S", time.gmtime())
    res = []
    for q in (q1, q2):
        r = pg.run_session("pinned", q, True)
        log.append(" ".join(q.split("\n")).strip())
        if r["crash"]:
            log.append("-- ExecuteSelect check_recovery_status end")
            records.append((f"{stamp}-crash-{induce}", {
                "t0_queries": " ".join(" ".join(t0_queries[:-1]).split("\n")), "crash": q}))
            induce += 1
            res.append(None)
        elif r["ok"]:
            log += [f"-- {r['rows']}", "-- 0.2"]
            res.append(r["rows"])
        else:
            raise SystemExit(f"unexpected error on pinned: {r['message']}")
    forced = args.force_discrepancy_record and res[0] == res[1]
    if res[0] != res[1] or forced:
        log.append(f"-- Error in geometry relations: {res[0]}, {res[1]}.")
        records.append((f"{stamp}-{induce}", {
            "query1": " ".join(q1.split("\n")), "res1": str(res[0]),
            "query2": " ".join(q2.split("\n")), "res2": str(res[1]),
            "t0_queries": " ".join(" ".join(t0_queries).split("\n"))}))
        induce += 1
    with tarfile.open(out / "log.tar.gz", "w:gz") as tf:
        def add(name, data: bytes):
            ti = tarfile.TarInfo(name)
            ti.size, ti.mtime, ti.mode = len(data), int(time.time()), 0o644
            tf.addfile(ti, io.BytesIO(data))
        add(f"log/spatter/result-{stamp}-0.log", ("\n".join(log) + "\n").encode())
        add(f"log/spatter/error-{stamp}-0.log", b"")
        for name, d in records:
            add(f"log/trigger-cases/{name}", json.dumps(d).encode())
    summary = {"seed": "dev", "synthetic": True, "family": args.family,
               "source": "X findings/A-relateng-crash-empty-polygon/reproduce.sql"
               if args.family == "A" else "X family-B finding 072283bc43b2", "query_pairs_attempted": 1,
               "discrepancies": sum(1 for n, _ in records if "-crash-" not in n),
               "crash_records": sum(1 for n, _ in records if "-crash-" in n),
               "results_on_pinned_when_built": [str(x) for x in res],
               "discrepancy_record_forced": forced}
    (out / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(json.dumps(summary, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

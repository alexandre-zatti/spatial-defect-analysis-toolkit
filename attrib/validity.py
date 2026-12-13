"""Q2 cell 2, pair list with validity recomputed (runs in the cell-2 runner, pinned server shared).

  python -I /q2/validity.py --run-root /runs --seeds 'lane-0/*' --out /out

For each seed folder of cell 3 (lane-*/seed-*, glob on 'lane-i/seed-n') and each table t0, t1:
ST_IsValid of every dumped row on the pinned server (one statement per row; an error or a crash
counts the row as not valid and is listed). Pairs: every unordered pair of distinct ids
(id_a < id_b) whose rows all have a non-NULL geometry and ST_IsValid = true. Spatter's stored
`valid` flag is kept for comparison only. Writes /out/pairlist.csv (seed, table, id_a, id_b) for
scc_pairs.pairs --pairs, /out/validity.jsonl (one line per row) and /out/validity-summary.json.
A seed whose t0.csv or t1.csv is missing is skipped by the sweep as well (listed).
An id that occurs on several rows of one table is listed; it is paired only when all its rows
are valid (the sweep then evaluates its last row, scc_pairs.pairs `by_id`).
"""
from __future__ import annotations

import argparse
import csv
import fnmatch
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.dont_write_bytecode = True
sys.path[:0] = ["/match"]          # python -I ignores PYTHONPATH
from scc_match import pg  # noqa: E402  (/match, read-only)
from scc_match.seedio import read_csv  # noqa: E402


def seed_folders(root: Path, globs):
    rels = sorted(f"{p.parent.name}/{p.name}" for p in root.glob("lane-*/seed-*")
                  if (p / "t0.csv").exists() and (p / "t1.csv").exists())
    if globs:
        rels = [r for r in rels if any(fnmatch.fnmatch(r, g) for g in globs)]
    return sorted(rels, key=lambda r: (r.split("/")[0], int(re.sub(r"\D", "", r.split("/")[1]) or 0)))


def is_valid(hexewkb: str):
    for attempt in (0, 1):
        conn = None
        try:
            conn = pg.connect("pinned")
            v = conn.execute("SELECT ST_IsValid(%s::geometry)", (hexewkb,)).fetchone()[0]
            conn.close()
            return bool(v), None
        except Exception as exc:  # noqa: BLE001
            msg = f"{type(exc).__name__}: {str(exc)[:200]}"
            try:
                if conn is not None:
                    conn.close()
            except Exception:  # noqa: BLE001
                pass
            if pg.is_crash(exc, conn):
                pg.wait_ready("pinned")
                return False, "crash: " + msg
            if attempt:
                return False, msg
    return False, "unreachable"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-root", default="/runs")
    ap.add_argument("--seeds", nargs="*", default=None)
    ap.add_argument("--out", default="/out")
    a = ap.parse_args()
    root, out = Path(a.run_root), Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    pg.ensure_work_db("pinned")
    c = Counter()
    dup_ids, errors = [], []
    with (out / "pairlist.csv").open("w", newline="", encoding="utf-8") as fp, \
            (out / "validity.jsonl").open("w", encoding="utf-8") as fv:
        w = csv.writer(fp)
        w.writerow(["seed", "table", "id_a", "id_b"])
        for rel in seed_folders(root, a.seeds):
            c["seeds"] += 1
            for table in ("t0", "t1"):
                rows = read_csv(root / rel / f"{table}.csv")
                by_id = defaultdict(list)
                for i, stored, h in rows:
                    c["rows"] += 1
                    if i is None:
                        c["rows_null_id"] += 1
                        continue
                    if not h:
                        ok, e = None, None
                        c["rows_null_geom"] += 1
                    else:
                        ok, e = is_valid(h)
                        if e:
                            errors.append({"seed": rel, "table": table, "id": i, "error": e})
                    c["rows_valid_recomputed"] += bool(ok)
                    c["rows_valid_stored"] += bool(stored)
                    c["rows_flag_differs"] += (h is not None and bool(ok) != bool(stored))
                    by_id[i].append(bool(ok))
                    fv.write(json.dumps({"seed": rel, "table": table, "id": i,
                                         "valid_stored": stored, "valid_recomputed": ok,
                                         "error": e}) + "\n")
                for i, vs in by_id.items():
                    if len(vs) > 1:
                        dup_ids.append({"seed": rel, "table": table, "id": i, "rows": len(vs)})
                ids = sorted(i for i, vs in by_id.items() if all(vs))
                n = len(by_id)
                c["pairs_all_ids"] += n * (n - 1) // 2
                for x in range(len(ids)):
                    for y in range(x + 1, len(ids)):
                        w.writerow([rel, table, ids[x], ids[y]])
                        c["pairs_listed"] += 1
                        c[f"pairs_listed_{table}"] += 1
    (out / "validity-summary.json").write_text(json.dumps(
        {"counts": dict(c), "duplicate_ids": dup_ids, "errors": errors,
         "pinned": pg.version("pinned")}, indent=1), encoding="utf-8")
    print(json.dumps(dict(c)), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

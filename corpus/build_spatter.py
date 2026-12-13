"""Spatter corpus: per run, lane and seed folder, every unordered pair of distinct rows within t0
and within t1, enumerated as the pair sweep did (pairs/scc_pairs/pairs.py
`all_pairs`: rows with an id sorted by id, pairs i < j with id_i < id_j). `swept` = 1 when both
rows are valid (stored flag t) and non-NULL, which is the sweep's set; other pairs are kept with
swept = 0. Checked against the sweep's pairs.csv (same (seed, table, id_a, id_b) set and same
pair key). Writes OUT/spatter.sqlite (tables pairs, geom, seeds) and OUT/spatter_counts.json.
"""
import csv
import hashlib
import json
import sqlite3
import os
import sys
import time
from collections import Counter, defaultdict

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import OUT, RUNS, SWEEPS, keys_of  # noqa: E402

import shapely  # noqa: E402

SCHEMA = """
CREATE TABLE pairs (pair_id INTEGER PRIMARY KEY, run TEXT, lane TEXT, seed TEXT, tbl TEXT,
  id1 INTEGER, id2 INTEGER, hex1 TEXT, hex2 TEXT, valid1 TEXT, valid2 TEXT, swept INTEGER,
  key1 TEXT, key2 TEXT, in_sweep_csv INTEGER, sweep_key_match INTEGER);
CREATE TABLE geom (key TEXT PRIMARY KEY, wkb BLOB, parse_error TEXT);
CREATE TABLE seeds (run TEXT, lane TEXT, seed TEXT, tbl TEXT, rows INTEGER, rows_no_id INTEGER,
  null_geom INTEGER, valid_t INTEGER, valid_f INTEGER, valid_other INTEGER, dup_ids INTEGER,
  pairs_all INTEGER, pairs_swept INTEGER);
"""


def read_csv(path):
    """As scc_match.seedio.read_csv: (id or None, True/False/None, hex or None), plus raw valid."""
    rows = []
    with path.open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            i = int(r["id"]) if r["id"] not in ("", None) else None
            raw = (r.get("valid") or "").strip()
            v = raw.lower()
            valid = True if v in ("t", "true", "1") else False if v in ("f", "false", "0") \
                else None
            h = (r.get("hexewkb") or "").strip() or None
            rows.append((i, valid, h, raw))
    return rows


def sweep_key(a_hex, b_hex):
    return hashlib.sha256(f"{a_hex.upper()}:{b_hex.upper()}".encode()).hexdigest()[:24]


def main() -> int:
    t_start = time.time()
    OUT.mkdir(parents=True, exist_ok=True)
    dst_path = OUT / "spatter.sqlite"
    if dst_path.exists():
        dst_path.unlink()
    dst = sqlite3.connect(dst_path)
    dst.executescript(SCHEMA)
    seen = set()
    report = {}
    for run, root in RUNS.items():
        # the sweep's enumeration
        sweep = {}
        sweep_rows = 0
        for f in sorted(SWEEPS[run].glob("lane-*/pairs.csv")):
            with f.open(newline="", encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    sweep_rows += 1
                    k = (r["seed"], r["table"], int(r["id_a"]), int(r["id_b"]))
                    if k in sweep:
                        report.setdefault(run, {}).setdefault("sweep_dup_rows", 0)
                        report[run]["sweep_dup_rows"] += 1
                    sweep[k] = (r["key"], r["valid_a"], r["valid_b"])
        c = Counter()
        matched = set()
        folders = sorted(p for p in root.glob("lane-*/seed-*")
                         if (p / "t0.csv").exists() and (p / "t1.csv").exists())
        no_tables = sorted(str(p.relative_to(root)) for p in root.glob("lane-*/seed-*")
                           if not ((p / "t0.csv").exists() and (p / "t1.csv").exists()))
        for folder in folders:
            lane, seed = folder.parent.name, folder.name
            rel = f"{lane}/{seed}"
            for tbl in ("t0", "t1"):
                rows = read_csv(folder / f"{tbl}.csv")
                ids = [r[0] for r in rows if r[0] is not None]
                dup = len(ids) - len(set(ids))
                rs = sorted([r for r in rows if r[0] is not None and r[2]], key=lambda r: r[0])
                out = []
                for i in range(len(rs)):
                    for j in range(i + 1, len(rs)):
                        a, b = rs[i], rs[j]
                        if not a[0] < b[0]:
                            continue
                        swept = int(a[1] is True and b[1] is True)
                        sk = (rel, tbl, a[0], b[0])
                        ins = sk in sweep
                        if ins:
                            matched.add(sk)
                        km = None
                        if ins:
                            km = int(sweep[sk][0] == sweep_key(a[2], b[2]))
                        out.append([run, lane, seed, tbl, a[0], b[0], a[2], b[2], a[3], b[3],
                                    swept, None, None, int(ins), km])
                        c["pairs_all"] += 1
                        c["pairs_swept"] += swept
                        c[f"{tbl}_swept"] += swept
                        c["swept_not_in_csv"] += swept and not ins
                        c["in_csv_not_swept"] += (not swept) and ins
                        c["key_mismatch"] += km == 0
                null_geom = sum(1 for r in rows if r[0] is not None and not r[2])
                dst.execute("INSERT INTO seeds VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (run, lane, seed, tbl, len(rows),
                             sum(1 for r in rows if r[0] is None), null_geom,
                             sum(1 for r in rows if r[1] is True),
                             sum(1 for r in rows if r[1] is False),
                             sum(1 for r in rows if r[1] is None), dup, len(out),
                             sum(o[10] for o in out)))
                c["rows"] += len(rows)
                c["dup_ids"] += dup
                c["null_geom"] += null_geom
                # geometry keys, once per distinct parsed geometry
                hexes = {r[2] for r in rs}
                hx = sorted(hexes)
                geoms = shapely.from_wkb(hx, on_invalid="ignore")
                keys, wkbs = keys_of(geoms)
                kmap = {}
                for h, k, w in zip(hx, keys, wkbs):
                    err = None
                    if k is None:
                        try:
                            shapely.from_wkb(h)
                            err = "parse"
                        except Exception as exc:  # noqa: BLE001
                            err = f"{type(exc).__name__}: {exc}"[:300]
                        k = "err:" + hashlib.sha256(h.upper().encode()).hexdigest()
                        w = None
                        c["parse_errors"] += 1
                    kmap[h] = k
                    if k not in seen:
                        seen.add(k)
                        dst.execute("INSERT INTO geom VALUES (?,?,?)", (k, w, err))
                for o in out:
                    o[11], o[12] = kmap[o[6]], kmap[o[7]]
                dst.executemany("INSERT INTO pairs (run,lane,seed,tbl,id1,id2,hex1,hex2,valid1,"
                                "valid2,swept,key1,key2,in_sweep_csv,sweep_key_match) "
                                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", out)
            c["seed_folders"] += 1
        dst.commit()
        unmatched = [list(k) for k in sweep if k not in matched]
        report.setdefault(run, {}).update(
            dict(c), sweep_csv_rows=sweep_rows, sweep_csv_distinct=len(sweep),
            sweep_csv_not_enumerated=len(unmatched),
            sweep_csv_not_enumerated_examples=unmatched[:5],
            seed_folders_without_tables=no_tables)
        print(run, json.dumps(report[run]), f"{time.time() - t_start:.0f} s", flush=True)
    dst.execute("CREATE INDEX pairs_run_tbl ON pairs(run, tbl)")
    dst.commit()
    dst.close()
    (OUT / "spatter_counts.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""E3 corpus: every stored pair of X/runs/e3/lane0..4.sqlite (read-only), regenerated from its
seed with the frozen generator of X (cell1/x, tavs.gen.generate_all) and compared as exact
WKT strings. Writes OUT/e3.sqlite (tables pairs, geom, regen) and OUT/e3_regen.json.

A mismatch is recorded, never repaired: the corpus keeps the stored a and b.
"""
import json
import sqlite3
import os
import sys
import time
from collections import Counter

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import GEN_ROOT, OUT, X, keys_of, ro_uri  # noqa: E402

sys.path.insert(0, str(GEN_ROOT))
import numpy as np  # noqa: E402
import shapely  # noqa: E402
from tavs import gen  # noqa: E402

E3 = X / "runs" / "e3"
SCHEMA = """
CREATE TABLE pairs (pair_id INTEGER PRIMARY KEY, lane INTEGER, seed INTEGER, kind TEXT,
  arm TEXT, idx INTEGER, coord TEXT, a_wkt TEXT, b_wkt TEXT, source TEXT, moves TEXT,
  orig_pair_id INTEGER, a_key TEXT, b_key TEXT,
  regen_a INTEGER, regen_b INTEGER, regen_coord INTEGER, regen_source INTEGER,
  regen_moves INTEGER);
CREATE TABLE geom (key TEXT PRIMARY KEY, wkb BLOB, parse_error TEXT);
CREATE TABLE regen (seed INTEGER, kind TEXT, arm TEXT, n INTEGER, a_match INTEGER,
  b_match INTEGER, both_match INTEGER, coord_match INTEGER, source_match INTEGER,
  moves_match INTEGER, missing_stored INTEGER);
"""


def main() -> int:
    t_start = time.time()
    camp = json.loads((E3 / "campaign.json").read_text(encoding="utf-8"))
    OUT.mkdir(parents=True, exist_ok=True)
    dst_path = OUT / "e3.sqlite"
    if dst_path.exists():
        dst_path.unlink()
    dst = sqlite3.connect(dst_path)
    dst.executescript(SCHEMA)
    seen_keys = set()
    examples = []
    totals = Counter()
    n_rows_stored = 0
    for lane, seeds in enumerate(camp["assignment"]):
        src = sqlite3.connect(ro_uri(E3 / f"lane{lane}.sqlite"), uri=True)
        n_lane = src.execute("SELECT count(*) FROM pairs").fetchone()[0]
        n_rows_stored += n_lane
        n_lane_done = 0
        for seed in seeds:
            for kind in camp["kinds"]:
                rows = src.execute(
                    "SELECT pair_id, arm, idx, coord, a, b, source, moves FROM pairs "
                    "WHERE seed=? AND kind=? ORDER BY arm, idx", (seed, kind)).fetchall()
                n_lane_done += len(rows)
                stored = {(r[1], r[2]): r for r in rows}
                regen = {}
                for i, d in enumerate(gen.generate_all(seed, camp["n"], kind)):
                    for arm, p in d.items():
                        regen[(arm, i)] = p
                cnt = {arm: Counter() for arm in camp["arms"]}
                out_rows, wkts = [], []
                for (arm, idx), r in sorted(stored.items()):
                    p = regen.get((arm, idx))
                    c = cnt.setdefault(arm, Counter())
                    c["n"] += 1
                    if p is None:
                        c["missing_regen"] += 1
                        ma = mb = mc = ms = mm = 0
                    else:
                        ma, mb = int(p.a == r[4]), int(p.b == r[5])
                        mc = int(p.coord == r[3])
                        ms = int(p.source == r[6])
                        mm = int(json.dumps(p.moves, ensure_ascii=False) == r[7])
                    c["a_match"] += ma
                    c["b_match"] += mb
                    c["both_match"] += ma and mb
                    c["coord_match"] += mc
                    c["source_match"] += ms
                    c["moves_match"] += mm
                    if (not (ma and mb)) and len(examples) < 5:
                        examples.append({"lane": lane, "seed": seed, "kind": kind, "arm": arm,
                                         "idx": idx, "stored_a": r[4], "stored_b": r[5],
                                         "regen_a": None if p is None else p.a,
                                         "regen_b": None if p is None else p.b})
                    out_rows.append([lane, seed, kind, arm, idx, r[3], r[4], r[5], r[6], r[7],
                                     r[0], None, None, ma, mb, mc, ms, mm])
                    wkts += [r[4], r[5]]
                missing_stored = Counter(a for (a, i) in regen if (a, i) not in stored)
                geoms = shapely.from_wkt(np.array(wkts, dtype=object), on_invalid="ignore")
                keys, wkbs = keys_of(geoms)
                new_geom = []
                for j, (k, w) in enumerate(zip(keys, wkbs)):
                    if k is None:
                        err = "parse"
                        try:
                            shapely.from_wkt(wkts[j])
                        except Exception as exc:  # noqa: BLE001
                            err = f"{type(exc).__name__}: {exc}"[:300]
                        import hashlib
                        k = "err:" + hashlib.sha256(wkts[j].encode()).hexdigest()
                        w = None
                    else:
                        err = None
                    out_rows[j // 2][11 + (j % 2)] = k
                    if k not in seen_keys:
                        seen_keys.add(k)
                        new_geom.append((k, w, err))
                dst.executemany("INSERT INTO pairs (lane,seed,kind,arm,idx,coord,a_wkt,b_wkt,"
                                "source,moves,orig_pair_id,a_key,b_key,regen_a,regen_b,"
                                "regen_coord,regen_source,regen_moves) "
                                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", out_rows)
                dst.executemany("INSERT INTO geom VALUES (?,?,?)", new_geom)
                for arm, c in cnt.items():
                    dst.execute("INSERT INTO regen VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                (seed, kind, arm, c["n"], c["a_match"], c["b_match"],
                                 c["both_match"], c["coord_match"], c["source_match"],
                                 c["moves_match"], missing_stored.get(arm, 0)))
                    for k2, v in c.items():
                        totals[k2] += v
                    totals["missing_stored"] += missing_stored.get(arm, 0)
                dst.commit()
                print(f"lane {lane} seed {seed} {kind}: {len(rows)} stored, "
                      f"{sum(c['both_match'] for c in cnt.values())} both match, "
                      f"{time.time() - t_start:.0f} s", flush=True)
        if n_lane_done != n_lane:
            print(f"WARNING lane {lane}: {n_lane} rows, {n_lane_done} read by seed/kind",
                  flush=True)
            totals["rows_outside_assignment"] += n_lane - n_lane_done
        src.close()
    dst.execute("CREATE INDEX pairs_arm_kind ON pairs(arm, kind)")
    dst.commit()
    dst.close()
    res = {"stored_rows": n_rows_stored, "totals": dict(totals), "examples": examples,
           "generator": str(GEN_ROOT), "seconds": round(time.time() - t_start, 1)}
    (OUT / "e3_regen.json").write_text(json.dumps(res, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in res.items() if k != "examples"}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

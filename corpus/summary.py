"""Summary counts per corpus group: pairs, distinct geometries (key and normalised key), and pairs
where at least one side has each feature. Totals only; no rule runs. Writes OUT/summary.csv and
OUT/summary.json. Spatter groups are reported for swept pairs (both rows valid; the
swept corpus) and, apart, for all unordered pairs."""
import csv
import json
import sqlite3
import os
import sys
from collections import defaultdict

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import OUT, ro_uri  # noqa: E402

LIM = 2 ** 20
FEATS = ["is_empty", "has_empty_member", "empty_dim_exceeds", "single_coll_member_top",
         "single_coll_member", "has_coll_member", "has_gc_member", "gc_point_line", "has_point",
         "has_line", "has_polygon", "closed_nonsimple_line", "not_all_int", "abs_ge_2p20",
         "feature_error", "form_any"]


def load_features():
    db = sqlite3.connect(ro_uri(OUT / "features.sqlite"), uri=True)
    out = {}
    q = ("SELECT key, norm_key, is_empty, has_empty_member, empty_dim_exceeds, "
         "single_coll_member_top, single_coll_member, has_coll_member, has_gc_member, gtype, "
         "has_point, has_line, has_polygon, closed_nonsimple_line, all_int, max_abs_coord, "
         "parse_error, error FROM features")
    for r in db.execute(q):
        (k, nk, ie, hem, ede, sct, sc, hcm, hgm, gt, hp, hl, hpo, cns, ai, mx, pe, er) = r
        gpl = gt == "GeometryCollection" and bool(hp) and bool(hl)
        f = {"is_empty": ie, "has_empty_member": hem, "empty_dim_exceeds": ede,
             "single_coll_member_top": sct, "single_coll_member": sc, "has_coll_member": hcm,
             "has_gc_member": hgm, "gc_point_line": gpl, "has_point": hp, "has_line": hl,
             "has_polygon": hpo, "closed_nonsimple_line": cns,
             "not_all_int": ai == 0, "abs_ge_2p20": mx is not None and mx >= LIM,
             "feature_error": bool(pe or er)}
        f["form_any"] = bool(hem or hcm or gpl or cns)
        out[k] = (nk, frozenset(n for n in FEATS if f.get(n)))
    db.close()
    return out


def tally(groups, gkey, k1, k2, feats):
    g = groups[gkey]
    g["pairs"] += 1
    g["_keys"].update((k1, k2))
    f1, f2 = feats.get(k1), feats.get(k2)
    if f1 is None or f2 is None:
        g["missing_features"] += 1
        return
    g["_norm"].update((f1[0], f2[0]))
    for n in f1[1] | f2[1]:
        g[n] += 1


def new_group():
    d = defaultdict(int)
    d["_keys"] = set()
    d["_norm"] = set()
    return d


def main() -> int:
    feats = load_features()
    groups = defaultdict(new_group)
    e3 = sqlite3.connect(ro_uri(OUT / "e3.sqlite"), uri=True)
    for arm, kind, k1, k2 in e3.execute("SELECT arm, kind, a_key, b_key FROM pairs"):
        for gk in (("e3", arm, kind), ("e3", arm, "*"), ("e3", "*", kind), ("e3", "*", "*")):
            tally(groups, gk, k1, k2, feats)
    e3.close()
    sp = sqlite3.connect(ro_uri(OUT / "spatter.sqlite"), uri=True)
    for run, tbl, sw, k1, k2 in sp.execute("SELECT run, tbl, swept, key1, key2 FROM pairs"):
        sel = ["all"] + (["swept"] if sw else [])
        for s in sel:
            for gk in ((f"spatter-{s}", run, tbl), (f"spatter-{s}", run, "*")):
                tally(groups, gk, k1, k2, feats)
    sp.close()
    rows = []
    for gk in sorted(groups):
        g = groups[gk]
        row = {"corpus": gk[0], "group1": gk[1], "group2": gk[2], "pairs": g["pairs"],
               "distinct_geoms": len(g["_keys"]), "distinct_norm_geoms": len(g["_norm"]),
               "missing_features": g["missing_features"]}
        row.update({n: g[n] for n in FEATS})
        rows.append(row)
    with (OUT / "summary.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    (OUT / "summary.json").write_text(json.dumps(
        {"note": "pairs where at least one side has the feature; e3 groups are (arm, kind), "
                 "spatter groups (run, table); spatter-swept = both rows valid (swept corpus); "
                 "form_any = has_empty_member or has_coll_member or gc_point_line or "
                 "closed_nonsimple_line (a reading of the form filter, not a rule); "
                 "abs_ge_2p20 = some coordinate with absolute value >= 2^20",
         "rows": rows}, indent=1), encoding="utf-8")
    for r in rows:
        print(json.dumps(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())

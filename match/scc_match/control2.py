"""Control 2: the B rule's pair-level part
(steps 3c and 3d) on known pairs, pinned image.

Positives: the 58 X family-B findings (runs/e3/triage/findings.json, rule R3 with "EMPTY" in
a or b, exactly X's `tavs.families.family` test). Each is checked for its own predicate, in the
flagged call's argument order (orientation ab: (a, b); ba: (b, a)). All must be accepted.

Negatives: E3 pairs from the degenerate arms (degen-int, degen-float) with an EMPTY member at any
nesting level (scc_has_empty_member on a or b) and no R3 violation in the lane store, excluding
pairs with a crash or harness-exception outcome (R3 was not fully evaluated on those). Candidates
are sorted by (lane, pair_id) and 58 drawn with random.Random(20261107).sample. Each is checked
for Contains and Within in both argument orders; it is rejected only if all four are rejected.

usage: python -m scc_match.control2 --out /data/control2
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import sqlite3
import sys
import time
import urllib.parse
from pathlib import Path

from . import pg, r3

SEED = 20261107
N = 58
X = Path(os.environ.get("SCC_X", "/x"))


def positives() -> list[dict]:
    d = json.loads((X / "runs/e3/triage/findings.json").read_text(encoding="utf-8"))
    fs = d["findings"] if isinstance(d, dict) else d
    out = []
    for f in fs:
        if f["rule"] == "R3" and "EMPTY" in f["a"] + f["b"]:
            first, second = (f["a"], f["b"]) if f["orientation"] == "ab" else (f["b"], f["a"])
            out.append({"item": f"B:{f['key_id']}", "key_id": f["key_id"], "pred": f["function"],
                        "orientation": f["orientation"], "sub": f["sub"], "coord": f["coord"],
                        "first": first, "second": second})
    return sorted(out, key=lambda x: x["key_id"])


def negative_candidates(conn) -> list[dict]:
    cands = []
    for lane in range(5):
        path = X / f"runs/e3/lane{lane}.sqlite"
        db = sqlite3.connect(f"file:{urllib.parse.quote(str(path))}?immutable=1", uri=True)
        rows = db.execute(
            """SELECT p.pair_id, p.a, p.b, p.arm, p.kind, p.seed, p.idx FROM pairs p
               WHERE p.arm IN ('degen-int', 'degen-float')
                 AND (p.a LIKE '%EMPTY%' OR p.b LIKE '%EMPTY%')
                 AND NOT EXISTS (SELECT 1 FROM violations v
                                 WHERE v.pair_id = p.pair_id AND v.rule = 'R3')
                 AND NOT EXISTS (SELECT 1 FROM outcomes o WHERE o.pair_id = p.pair_id
                                 AND o.kind IN ('crash', 'harness_exception'))
               ORDER BY p.pair_id""").fetchall()
        db.close()
        for i in range(0, len(rows), 2000):
            chunk = rows[i:i + 2000]
            flags = conn.execute(
                "SELECT array_agg(scc_has_empty_member(ST_GeomFromText(a)) "
                "OR scc_has_empty_member(ST_GeomFromText(b)) ORDER BY o) "
                "FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY u(a, b, o)",
                ([r[1] for r in chunk], [r[2] for r in chunk])).fetchone()[0]
            for r, fl in zip(chunk, flags):
                if fl:
                    cands.append({"lane": lane, "pair_id": r[0], "a": r[1], "b": r[2],
                                  "arm": r[3], "kind": r[4], "seed": r[5], "idx": r[6]})
    return cands


def check(conn, first: str, second: str, pred: str) -> dict:
    return r3.pair_rule(conn, r3.hex_of_wkt(conn, first), r3.hex_of_wkt(conn, second), pred)


def brief(res: dict) -> dict:
    keep = {k: res.get(k) for k in ("pred", "accepted", "step", "reason", "has_empty_member",
                                    "wkt_from", "a_clean", "b_clean")}
    for k in ("r3_before", "r3_after"):
        if k in res:
            keep[k] = {kk: res[k][kk] for kk in ("disagree", "complete", "violations",
                                                 "outcomes")}
    return keep


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/data/control2")
    args = ap.parse_args(argv)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    pg.ensure_work_db("pinned")
    t0 = time.time()
    rows, details = [], []
    with pg.connect("pinned") as conn:
        ver = pg.version("pinned")
        pos = positives()
        for p in pos:
            res = check(conn, p["first"], p["second"], p["pred"])
            ok = res["accepted"]
            rows.append({"set": "positive", "item": p["item"], "pred": p["pred"],
                         "orientation": p["orientation"], "expected": "accept",
                         "result": "accept" if ok else "reject", "pass": ok,
                         "reason": res["reason"]})
            details.append({**p, "result": brief(res)})
            print(f"{'PASS' if ok else 'FAIL'} {p['item']} {p['pred']} {p['orientation']}: "
                  f"{res['reason']}", flush=True)
        cands = negative_candidates(conn)
        cands.sort(key=lambda c: (c["lane"], c["pair_id"]))
        draw = random.Random(SEED).sample(cands, N)
        for c in draw:
            combos = []
            for pred in r3.B_PREDICATES:
                for o, (x, y) in (("ab", (c["a"], c["b"])), ("ba", (c["b"], c["a"]))):
                    res = check(conn, x, y, pred)
                    combos.append({"pred": pred, "orientation": o, **brief(res)})
            acc = [f"{k['pred']} {k['orientation']}" for k in combos if k["accepted"]]
            ok = not acc
            item = f"E3:lane{c['lane']}:{c['pair_id']}"
            reasons = sorted({k["reason"] for k in combos})
            rows.append({"set": "negative", "item": item, "pred": "Contains,Within",
                         "orientation": "ab,ba", "expected": "reject",
                         "result": "reject" if ok else "accept (" + "; ".join(acc) + ")",
                         "pass": ok, "reason": " | ".join(reasons)})
            details.append({**c, "item": item, "combos": combos})
            print(f"{'PASS' if ok else 'FAIL'} {item} ({c['arm']}, {c['kind']}): "
                  f"{' | '.join(reasons)}", flush=True)
    with (out / "control2.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    npos = sum(1 for r in rows if r["set"] == "positive")
    nneg = sum(1 for r in rows if r["set"] == "negative")
    summary = {
        "control": "B rule on known pairs (control 2)",
        "postgis_full_version": ver,
        "positives": npos, "positives_accepted": sum(r["pass"] for r in rows
                                                     if r["set"] == "positive"),
        "negatives": nneg, "negatives_rejected": sum(r["pass"] for r in rows
                                                     if r["set"] == "negative"),
        "negative_candidates": len(cands), "draw_seed": SEED,
        "negative_draw": [f"lane{c['lane']}:{c['pair_id']}" for c in draw],
        "failed_items": [r["item"] for r in rows if not r["pass"]],
        "pass": all(r["pass"] for r in rows) and npos == 58 and nneg == 58,
        "seconds": round(time.time() - t0, 1),
    }
    (out / "control2-summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    (out / "control2-details.json").write_text(json.dumps(details, indent=1, default=str),
                                               encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "negative_draw"}, indent=1))
    return 0 if summary["pass"] else 2


if __name__ == "__main__":
    sys.exit(main())

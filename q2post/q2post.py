"""Q2 post-chain container checks. Three checks on the
finished Q2 data Q (journal-2026-11-09/q2), read-only on Q; outputs under --out.

Host commands (Python with requirements.txt, no database):
  plan    --out O [--smoke]   plan/step1-flags.jsonl, plan/reach-lane-<L>.jsonl (+ counts check),
                              plan/step3-reps.jsonl, plan/plan.json. --smoke: step 2 on lane 0, first
                              seed only (steps 1 and 3 planned in full).
  report  --out O             reach-sweep.csv, reach-within-errors.csv, reach-hits.jsonl,
                              b-errors-summary.csv, replay.csv, report.json
Container commands (runner of compose.q2post.yaml; /work = O):
  b-errors --work /work                  check 1 (pinned)
  reach    --work /work --lane L         check 2, one lane (pinned); resumable
  replay   --work /work                  check 3 (pinned and the GEOS-main image)

Check 1 (B rule-error kinds). Flags of Q/attrib/attribution.csv with status rule-error whose cell
is cell2, or cell3 with transformation (second field of the pipe-separated group) Affine3D.
Candidates as attrib.py derived them: the flag's candidate input keys in Q/attrib/plan.sqlite,
with the inputs' stored texts, format and wrap (a wrap is applied on pinned as attrib.py
eval_input does). rules.run_rule("B", x, y, fmt) in both orders per candidate, full result kept
(per_predicate, including per_predicate.Within.error). Flag verdict: holds > rule-error >
does-not-hold over candidates and orders. Error kind: "<predicate>:<step>:<kind>" of every failed
predicate step; within_error_kinds lists Within's.
Check 2 (reach of cell 3's tables for B, O2, N2). Pairs: per lane, seed and table (t0, t1) every
unordered pair of distinct ids id_a < id_b whose rows all have a non-NULL geometry and
ST_IsValid = true as recorded in Q/cell2/lane-L/validity.jsonl (validity.py's rule); the
geometry is the id's last row (the sweep's by_id). Checked against Q/cell2/lane-L/pairlist.csv
(pair set) and evals.jsonl (distinct key set, key = sha256(HEX_A:HEX_B)[:24], scc_pairs key_of).
Filters and features of reach/reach.py (bits_of, pair_filters; corpus features):
B: emp (either geometry empty or with an empty member at any depth); N2: n2 (top-level
GeometryCollection whose only member is a collection); O2: o2 (in one order the first has a
non-empty line part and the second is a collection with non-empty point and line parts). Each
distinct key passing a filter runs rules.run_rule(rule, x, y, "hex") in both orders (verdicts
combined as reach's combine). Flagged by cell 2: the key carries a counted violation in
Q/cell2/lane-L/violations.jsonl other than R11 (attrib.py plan_cell2's flag set without the
crash items).
Check 3 (GEOS-main replay). Cell-2 flags with status unmatched in the groups whose rule | sub is
"R9 | m(U)-m(a)-m(b)+m(I)" or "R10 | dim(Union) = max(dim a, dim b)" (all type signatures),
the first 5 per group by flag_id. Each property's two sides recomputed as X's tavs/rules.py
computes them (R9: m(ST_Union(a,b)) vs m(a) + m(b) - m(ST_Intersection(a,b)), m = ST_Area for
dimension 2, else ST_Length; R10: ST_Dimension(ST_Union(a,b)) vs max(ST_Dimension(a),
ST_Dimension(b))), one statement in a fresh session per server, on pinned (PostGIS 3.6.4, GEOS
3.14.1) and on tavs-geos:fix-2c8e04fa (label tavs.geos.commit 2c8e04fa, GEOS main head at the
time of the run; PostGIS master of its base image).
A file STOP in the work folder stops the container commands between items (exit 3).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

sys.dont_write_bytecode = True
csv.field_size_limit(10 ** 9)
IN_CONTAINER = Path("/ledger/scc_ledger").exists()
D = Path(os.environ.get("SCC_DATA_DIR", "data"), "journal-2026-11-09")
Q = D / "q2"
REACH_CODE = str(Path(__file__).resolve().parents[1] / "reach")
CLASSES = ["B", "O2", "N2"]
FILTER_OF = {"B": "emp", "O2": "o2", "N2": "n2"}
R9 = "R9 | m(U)-m(a)-m(b)+m(I)"
R10U = "R10 | dim(Union) = max(dim a, dim b)"
PER_GROUP = 5


def jdump(o) -> str:
    return json.dumps(o, default=str, ensure_ascii=False, separators=(",", ":"))


def read_jsonl(p: Path):
    if not p.exists():
        return
    with p.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    pass


def write_jsonl(p: Path, rows) -> int:
    p.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with p.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(jdump(r) + "\n")
            n += 1
    return n


def key_of(a_hex: str, b_hex: str) -> str:
    """Same key as pairs/scc_pairs/pairs.py key_of."""
    return hashlib.sha256(f"{a_hex.upper()}:{b_hex.upper()}".encode()).hexdigest()[:24]


def combine(vs) -> str:
    vs = list(vs)
    if "holds" in vs:
        return "holds"
    if "rule-error" in vs:
        return "rule-error"
    return "does-not-hold"


def seed_num(rel: str) -> int:
    return int(re.sub(r"\D", "", rel.split("/")[1]) or 0)


def read_table(path: Path) -> list[tuple]:
    """As match/scc_match/seedio.py read_csv: (id or None, valid flag, hex or None)."""
    rows = []
    with path.open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            i = int(r["id"]) if r["id"] not in ("", None) else None
            v = (r.get("valid") or "").strip().lower()
            valid = True if v in ("t", "true", "1") else False if v in ("f", "false", "0") else None
            h = (r.get("hexewkb") or "").strip() or None
            rows.append((i, valid, h))
    return rows


def ro(path: Path):
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)


# --- plan (host) ---------------------------------------------------------------------------------

def attribution_rows():
    with (Q / "attrib" / "attribution.csv").open(newline="", encoding="utf-8") as fh:
        yield from csv.DictReader(fh)


def plan_flags(ids: list[str]) -> dict:
    """flag_id -> {"candidates": [input rows], "detail": {...}} from Q/attrib/plan.sqlite."""
    db = ro(Q / "attrib" / "plan.sqlite")
    out = {}
    for fid in ids:
        det, cands, rules = db.execute("SELECT detail, candidates, rules FROM flags WHERE "
                                       "flag_id = ?", (fid,)).fetchone()
        rows = []
        for k in json.loads(cands):
            a, b, fmt, wrap = db.execute("SELECT a_text, b_text, fmt, wrap FROM inputs WHERE "
                                         "input_key = ?", (k,)).fetchone()
            rows.append({"input_key": k, "a": a, "b": b, "fmt": fmt, "wrap": wrap})
        out[fid] = {"candidates": rows, "detail": json.loads(det), "rules": rules}
    db.close()
    return out


def attrib_b(keys: set) -> dict:
    """input_key -> attrib's stored B result (verdict, reasons per order) for comparison."""
    out = {}
    for f in sorted((Q / "attrib" / "results").glob("*.jsonl")):
        for r in read_jsonl(f):
            if r["input_key"] in keys:
                out[r["input_key"]] = {"verdict": r["verdicts"].get("B"),
                                       "orders": (r["results"].get("B") or {}).get("orders"),
                                       "wrap_error": r.get("wrap_error")}
    return out


def plan_step1(out: Path) -> dict:
    sel = []
    for r in attribution_rows():
        if r["status"] != "rule-error":
            continue
        g = [x.strip() for x in r["group"].split("|")]
        tf = g[1] if r["cell"] == "cell3" and len(g) > 1 else None
        if r["cell"] == "cell2" or (r["cell"] == "cell3" and tf == "Affine3D"):
            sel.append({"flag_id": r["flag_id"], "cell": r["cell"], "lane": r["lane"],
                        "transformation": tf, "group": r["group"],
                        "attrib_rules_error": r["rules_error"],
                        "attrib_n_candidates": int(r["n_candidates"])})
    pf = plan_flags([s["flag_id"] for s in sel])
    keys = {c["input_key"] for v in pf.values() for c in v["candidates"]}
    ab = attrib_b(keys)
    for s in sel:
        s["candidates"] = pf[s["flag_id"]]["candidates"]
        for c in s["candidates"]:
            c["attrib_b"] = ab.get(c["input_key"])
    write_jsonl(out / "plan" / "step1-flags.jsonl", sel)
    c = Counter(s["cell"] for s in sel)
    return {"flags": len(sel), "cell2": c["cell2"], "cell3_affine3d": c["cell3"],
            "expected": {"cell2": 10, "cell3_affine3d": 35},
            "candidates": sum(len(s["candidates"]) for s in sel), "distinct_inputs": len(keys)}


def reach_helpers():
    if REACH_CODE not in sys.path:
        sys.path.insert(0, REACH_CODE)
    import shapely
    import reach  # noqa: E402  (reach/reach.py, host mode; corpus features)
    return reach, shapely


def lane_pairs(lane: int, only_first_seed: bool):
    """Rebuild the pair list of one lane from cell 3's tables and validity.jsonl."""
    ld = Q / "cell2" / f"lane-{lane}"
    valid = defaultdict(list)
    for r in read_jsonl(ld / "validity.jsonl"):
        valid[(r["seed"], r["table"], r["id"])].append(bool(r["valid_recomputed"]))
    seeds = sorted({s for s, _, _ in valid}, key=seed_num)
    # the sweep only covers seeds with both tables (validity.py seed_folders)
    seeds = [s for s in seeds if (Q / "cell3" / s / "t0.csv").exists()
             and (Q / "cell3" / s / "t1.csv").exists()]
    if only_first_seed:
        seeds = seeds[:1]
    pairs = []
    for rel in seeds:
        for t in ("t0", "t1"):
            rows = read_table(Q / "cell3" / rel / f"{t}.csv")
            by_id = {}
            for i, _, h in rows:
                if i is not None:
                    by_id[i] = h          # last row of the id (scc_pairs eval, --pairs path)
            ids = sorted(i for i in by_id if valid.get((rel, t, i)) and all(valid[(rel, t, i)]))
            for x in range(len(ids)):
                for y in range(x + 1, len(ids)):
                    pairs.append((rel, t, ids[x], ids[y], by_id[ids[x]], by_id[ids[y]]))
    return seeds, pairs


def plan_step2(out: Path, lanes: list[int], smoke: bool) -> dict:
    reach, shapely = reach_helpers()
    res = {}
    for lane in lanes:
        ld = Q / "cell2" / f"lane-{lane}"
        seeds, pairs = lane_pairs(lane, smoke)
        sset = set(seeds)
        listed = []
        with (ld / "pairlist.csv").open(newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                if r["seed"] in sset:
                    listed.append((r["seed"], r["table"], int(r["id_a"]), int(r["id_b"])))
        row_keys = {}
        with (ld / "pairs.csv").open(newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                if r["seed"] in sset:
                    row_keys[(r["seed"], r["table"], int(r["id_a"]), int(r["id_b"]))] = r["key"]
        mine = [(p[0], p[1], p[2], p[3]) for p in pairs]
        keys = {}
        for p in pairs:
            keys.setdefault(key_of(p[4], p[5]), p)
        ev_keys = {r["key"] for r in read_jsonl(ld / "evals.jsonl")}
        chk = {"seeds": len(seeds), "pairs_rebuilt": len(pairs), "pairlist_rows": len(listed),
               "pair_set_equal_pairlist": set(mine) == set(listed) and len(mine) == len(listed),
               "row_keys_equal_pairs_csv": all(row_keys.get(m) == key_of(p[4], p[5])
                                               for m, p in zip(mine, pairs)),
               "distinct_keys": len(keys), "evals_keys": len(ev_keys),
               "key_set_equal_evals": set(keys) == ev_keys}
        if smoke:   # evals keys of other seeds may come first (first_seen): compare the rows
            chk["key_set_equal_evals"] = None
            chk["keys_in_evals"] = sum(k in ev_keys for k in keys)
        bits, c = {}, Counter()
        q = []
        for k, (rel, t, ia, ib, ha, hb) in keys.items():
            for h in (ha, hb):
                if h not in bits:
                    bits[h] = reach.bits_of(reach.features(shapely.from_wkb(bytes.fromhex(h))))
            f = reach.pair_filters(bits[ha], bits[hb])
            rules = [r for r in CLASSES if f[FILTER_OF[r]]]
            for r in rules:
                c[f"candidates_{r}"] += 1
            if rules:
                q.append({"key": k, "a": ha, "b": hb, "rules": rules, "filters": f,
                          "first": {"seed": rel, "table": t, "id_a": ia, "id_b": ib}})
        chk.update(c)
        chk["queued"] = write_jsonl(out / "plan" / f"reach-lane-{lane}.jsonl", q)
        res[f"lane-{lane}"] = chk
        print(f"plan reach lane {lane}: {jdump(chk)}", flush=True)
    return res


def plan_step3(out: Path) -> dict:
    groups = {R9: [], R10U: []}
    for r in attribution_rows():
        if r["cell"] != "cell2" or r["status"] != "unmatched":
            continue
        g = " | ".join(x.strip() for x in r["group"].split("|")[:2])
        if g in groups:
            groups[g].append(r)
    reps = []
    pf_ids = []
    for g, rows in groups.items():
        for r in sorted(rows, key=lambda x: x["flag_id"])[:PER_GROUP]:
            pf_ids.append(r["flag_id"])
            reps.append({"flag_id": r["flag_id"], "lane": int(r["lane"]), "seed": r["seed"],
                         "group_rule_sub": g, "group": r["group"],
                         "group_flags_unmatched": len(rows)})
    pf = plan_flags(pf_ids)
    ev_need = defaultdict(set)
    for rep in reps:
        ev_need[rep["lane"]].add(pf[rep["flag_id"]]["detail"]["key"])
    hexes, viol = {}, {}
    for lane, ks in ev_need.items():
        ld = Q / "cell2" / f"lane-{lane}"
        for r in read_jsonl(ld / "evals.jsonl"):
            if r["key"] in ks:
                hexes[r["key"]] = (r["hex_a"], r["hex_b"], r.get("wkt_a"), r.get("wkt_b"))
        for v in read_jsonl(ld / "violations.jsonl"):
            if v["key"] in ks and v["rule"] in ("R9", "R10"):
                viol.setdefault((v["key"], v["seed"], v["table"], v["id_a"], v["id_b"],
                                 v["rule"], v["sub"]), v)
    for rep in reps:
        det = pf[rep["flag_id"]]["detail"]
        ha, hb, wa, wb = hexes[det["key"]]
        rep.update(key=det["key"], table=det["table"], id_a=det["id_a"], id_b=det["id_b"],
                   rule=det["rule"], sub=det["sub"], hex_a=ha, hex_b=hb,
                   sweep_wkt_a=wa, sweep_wkt_b=wb)
        v = viol.get((det["key"], rep["seed"], det["table"], det["id_a"], det["id_b"],
                      det["rule"], det["sub"]))
        rep["stored_violation"] = {k: v.get(k) for k in ("band", "tier", "raw", "paths")} \
            if v else None
    write_jsonl(out / "plan" / "step3-reps.jsonl", reps)
    return {"representatives": len(reps),
            "per_group": dict(Counter(r["group_rule_sub"] for r in reps)),
            "group_unmatched_flags": {g: len(v) for g, v in groups.items()}}


def cmd_plan(a) -> int:
    out = Path(a.out)
    (out / "plan").mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    rep = {"q2": str(Q), "smoke": a.smoke, "time": time.strftime("%Y-%m-%dT%H:%M:%S")}
    rep["step1"] = plan_step1(out)
    print("plan step1", jdump(rep["step1"]), flush=True)
    rep["step3"] = plan_step3(out)
    print("plan step3", jdump(rep["step3"]), flush=True)
    lanes = [0] if a.smoke else [0, 1, 2, 3, 4]
    rep["step2"] = plan_step2(out, lanes, a.smoke)
    rep["seconds"] = round(time.time() - t0, 1)
    (out / "plan" / "plan.json").write_text(json.dumps(rep, indent=1), encoding="utf-8")
    bad = []
    s1 = rep["step1"]
    if (s1["cell2"], s1["cell3_affine3d"]) != (10, 35):
        bad.append("step1 flag counts differ from the expected (10, 35)")
    for ln, v in rep["step2"].items():
        if not v["pair_set_equal_pairlist"] or not v["row_keys_equal_pairs_csv"]:
            bad.append(f"{ln}: rebuilt pairs differ from pairlist.csv/pairs.csv")
        if v["key_set_equal_evals"] is False:
            bad.append(f"{ln}: distinct keys differ from evals.jsonl")
    if bad:
        print("PLAN CHECK FAILED: " + "; ".join(bad), flush=True)
        return 2
    print("plan ok", flush=True)
    return 0


# --- container commands --------------------------------------------------------------------------

def ledger():
    if "/ledger" not in sys.path:
        sys.path.insert(0, "/ledger")   # python -I ignores PYTHONPATH
    from scc_ledger import db, rules as rules_mod
    return db, rules_mod


def stop(work: Path) -> bool:
    return (work / "STOP").exists()


def error_kinds(b: dict) -> list[str]:
    """'<predicate>:<step>:<kind>' of every failed B step (rule-level errors as '*')."""
    out = []
    ev = b.get("evidence") or {}
    if ev.get("error"):
        e = ev["error"]
        out.append(f"*:{e.get('step')}:{e.get('kind')}")
    elif b.get("verdict") == "rule-error" and not ev.get("per_predicate"):
        out.append(f"*:harness:{(b.get('reason') or '')[:80]}")
    for p, d in (ev.get("per_predicate") or {}).items():
        if d.get("error"):
            out.append(f"{p}:{d['error'].get('step')}:{d['error'].get('kind')}")
    return out


def cmd_b_errors(a) -> int:
    db, rules_mod = ledger()
    work = Path(a.work)
    ver = db.setup("pinned")
    dest = work / "step1" / "b-errors.jsonl"
    dest.parent.mkdir(parents=True, exist_ok=True)
    done = {r["flag_id"] for r in read_jsonl(dest)}
    flags = [f for f in read_jsonl(work / "plan" / "step1-flags.jsonl") if f["flag_id"] not in done]
    (work / "step1" / "versions.json").write_text(json.dumps({"pinned": ver}, indent=1),
                                                  encoding="utf-8")
    print(f"b-errors: {len(done)} done, {len(flags)} to run", flush=True)
    with dest.open("a", encoding="utf-8") as fh:
        for i, f in enumerate(flags, 1):
            if stop(work):
                return 3
            t0 = time.perf_counter()
            cands, vs, kinds, wkinds = [], [], Counter(), Counter()
            for c in f["candidates"]:
                x, y, fmt = c["a"], c["b"], c["fmt"]
                rec = {"input_key": c["input_key"], "wrap": c["wrap"],
                       "attrib_b_verdict": (c.get("attrib_b") or {}).get("verdict")}
                if c["wrap"]:
                    xs = "ST_ForceCollection(%(a)s::geometry)" if c["wrap"] == "a" else "%(a)s::geometry"
                    ys = "ST_ForceCollection(%(b)s::geometry)" if c["wrap"] == "b" else "%(b)s::geometry"
                    r = db.call("pinned", f"SELECT encode(ST_AsEWKB({xs}), 'hex'), "
                                f"encode(ST_AsEWKB({ys}), 'hex')", {"a": x, "b": y})
                    if not r["ok"]:
                        rec["wrap_error"] = {k: r[k] for k in ("crash", "error", "message")}
                        rec["verdict"] = "rule-error"
                        kinds["*:wrap:" + str(r["error"])] += 1
                        vs.append("rule-error")
                        cands.append(rec)
                        continue
                    x, y, fmt = r["value"][0], r["value"][1], "hex"
                orders = {"ab": rules_mod.run_rule("B", x, y, fmt),
                          "ba": rules_mod.run_rule("B", y, x, fmt)}
                rec["orders"] = orders
                rec["verdict"] = combine(o["verdict"] for o in orders.values())
                for o, res in orders.items():
                    for k in error_kinds(res):
                        kinds[k] += 1
                        if k.startswith("Within:"):
                            wkinds[k] += 1
                vs.append(rec["verdict"])
                cands.append(rec)
            out = {"flag_id": f["flag_id"], "cell": f["cell"], "lane": f["lane"],
                   "transformation": f["transformation"], "group": f["group"],
                   "attrib_rules_error": f["attrib_rules_error"], "verdict": combine(vs),
                   "error_kinds": dict(kinds), "within_error_kinds": dict(wkinds),
                   "error_kind": ";".join(sorted(kinds)) or None,
                   "candidates": cands, "seconds": round(time.perf_counter() - t0, 3)}
            fh.write(jdump(out) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
            print(f"[{i}/{len(flags)}] {f['flag_id']}: {out['verdict']} {out['error_kind']}",
                  flush=True)
    (work / "step1" / "b-errors.done").write_text("0", encoding="utf-8")
    return 0


def cmd_reach(a) -> int:
    db, rules_mod = ledger()
    work = Path(a.work)
    ver = db.setup("pinned")
    rdir = work / "step2"
    rdir.mkdir(parents=True, exist_ok=True)
    dest = rdir / f"reach-lane-{a.lane}.jsonl"
    done = {r["key"] for r in read_jsonl(dest)}
    todo = [r for r in read_jsonl(work / "plan" / f"reach-lane-{a.lane}.jsonl")
            if r["key"] not in done]
    (rdir / f"reach-lane-{a.lane}.versions.json").write_text(
        json.dumps({"pinned": ver}, indent=1), encoding="utf-8")
    print(f"reach lane {a.lane}: {len(done)} done, {len(todo)} to evaluate", flush=True)
    t0 = time.time()
    with dest.open("a", encoding="utf-8") as fh:
        for i, it in enumerate(todo, 1):
            if stop(work):
                print("STOP file found", flush=True)
                return 3
            t1 = time.perf_counter()
            rec = {"key": it["key"], "first": it["first"], "filters": it["filters"],
                   "verdicts": {}, "results": {}}
            for rule in it["rules"]:
                per = {"ab": rules_mod.run_rule(rule, it["a"], it["b"], "hex"),
                       "ba": rules_mod.run_rule(rule, it["b"], it["a"], "hex")}
                rec["verdicts"][rule] = combine(o["verdict"] for o in per.values())
                rec["results"][rule] = per
                if rule == "B":
                    rec["b_within_error_kinds"] = sorted(
                        k for o in per.values() for k in error_kinds(o) if k.startswith("Within:"))
            rec["seconds"] = round(time.perf_counter() - t1, 3)
            fh.write(jdump(rec) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
            if i % 50 == 0 or i == len(todo):
                print(f"[{i}/{len(todo)}] {time.time() - t0:.0f} s; {rec['verdicts']}",
                      flush=True)
    (rdir / f"reach-lane-{a.lane}.done").write_text(
        jdump({"n": len(todo), "seconds": round(time.time() - t0, 1)}), encoding="utf-8")
    return 0


SQL_R9 = """WITH g AS (SELECT %(a)s::geometry a, %(b)s::geometry b),
s AS (SELECT a, b, ST_Dimension(a) da, ST_Dimension(b) db, ST_Union(a, b) u,
             ST_Intersection(a, b) i FROM g)
SELECT da, db,
  CASE WHEN da = 2 THEN ST_Area(u) ELSE ST_Length(u) END,
  CASE WHEN da = 2 THEN ST_Area(a) ELSE ST_Length(a) END,
  CASE WHEN da = 2 THEN ST_Area(b) ELSE ST_Length(b) END,
  CASE WHEN da = 2 THEN ST_Area(i) ELSE ST_Length(i) END,
  ST_IsSimple(a), ST_IsSimple(b), left(ST_AsText(u), 400), left(ST_AsText(i), 400) FROM s"""
SQL_R10U = """WITH g AS (SELECT %(a)s::geometry a, %(b)s::geometry b),
s AS (SELECT a, b, ST_Union(a, b) u FROM g)
SELECT ST_Dimension(u), ST_Dimension(a), ST_Dimension(b), ST_IsEmpty(a), ST_IsEmpty(b),
  ST_IsEmpty(u), left(ST_AsText(u), 400) FROM s"""


def sides(rep: dict, r: dict) -> dict:
    out = {k: r[k] for k in ("ok", "crash", "error", "message")}
    if not r["ok"]:
        return out
    v = r["value"]
    if rep["group_rule_sub"] == R9:
        da, db_, mu, ma, mb, mi, sa, sb, tu, ti = v
        out.update(dim_a=da, dim_b=db_, m_U=mu, m_a=ma, m_b=mb, m_I=mi, simple_a=sa,
                   simple_b=sb, union=tu, intersection=ti, left=mu,
                   right=None if None in (ma, mb, mi) else ma + mb - mi,
                   difference=None if None in (mu, ma, mb, mi) else mu - ma - mb + mi)
    else:
        du, da, db_, ea, eb, eu, tu = v
        out.update(dim_union=du, dim_a=da, dim_b=db_, empty_a=ea, empty_b=eb, empty_union=eu,
                   union=tu, left=du, right=None if da is None or db_ is None else max(da, db_))
        out["sides_differ"] = out["left"] != out["right"]
    if rep["group_rule_sub"] == R9:
        out["sides_differ"] = out["difference"] not in (None, 0, 0.0)
    return out


def cmd_replay(a) -> int:
    db, _ = ledger()
    work = Path(a.work)
    vers = {t: db.setup(t) for t in ("pinned", "fix")}
    reps = list(read_jsonl(work / "plan" / "step3-reps.jsonl"))
    dest = work / "step3" / "replay.jsonl"
    dest.parent.mkdir(parents=True, exist_ok=True)
    (work / "step3" / "versions.json").write_text(json.dumps(vers, indent=1), encoding="utf-8")
    with dest.open("w", encoding="utf-8") as fh:
        for rep in reps:
            if stop(work):
                return 3
            p = {"a": rep["hex_a"], "b": rep["hex_b"]}
            w = db.call("pinned", "SELECT ST_AsEWKT(%(a)s::geometry), ST_AsEWKT(%(b)s::geometry)", p)
            sql = SQL_R9 if rep["group_rule_sub"] == R9 else SQL_R10U
            res = {t: sides(rep, db.call(t, sql, p)) for t in ("pinned", "fix")}
            out = {k: rep[k] for k in ("flag_id", "lane", "seed", "table", "id_a", "id_b", "key",
                                       "group_rule_sub", "group", "stored_violation")}
            out.update(wkt_a=w["value"][0] if w["ok"] else rep.get("sweep_wkt_a"),
                       wkt_b=w["value"][1] if w["ok"] else rep.get("sweep_wkt_b"),
                       wkt_source="pinned ST_AsEWKT" if w["ok"] else "sweep wkt",
                       hex_a=rep["hex_a"], hex_b=rep["hex_b"], servers=res)
            fh.write(jdump(out) + "\n")
            fh.flush()
            print(f"{rep['flag_id']}: pinned {res['pinned'].get('left')} vs "
                  f"{res['pinned'].get('right')}; geos-main {res['fix'].get('left')} vs "
                  f"{res['fix'].get('right')}", flush=True)
    (work / "step3" / "replay.done").write_text("0", encoding="utf-8")
    return 0


# --- report (host) -------------------------------------------------------------------------------

def cmd_report(a) -> int:
    out = Path(a.out)
    rep = {}
    # check 1
    rows = list(read_jsonl(out / "step1" / "b-errors.jsonl"))
    if rows:
        c = Counter((r["cell"], r["transformation"] or "-", r["verdict"], r["error_kind"] or "-")
                    for r in rows)
        with (out / "b-errors-summary.csv").open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["cell", "transformation", "verdict", "error_kind", "flags"])
            for k, n in sorted(c.items()):
                w.writerow([*k, n])
        rep["step1"] = {"flags": len(rows), "verdicts": dict(Counter(r["verdict"] for r in rows)),
                        "within_error_kinds": dict(sum((Counter(r["within_error_kinds"])
                                                        for r in rows), Counter()))}
    # check 2
    table, wk, hits = [], [], []
    for lane in range(5):
        res_f = out / "step2" / f"reach-lane-{lane}.jsonl"
        plan_f = out / "plan" / f"reach-lane-{lane}.jsonl"
        if not plan_f.exists():
            continue
        flagged = defaultdict(set)
        for v in read_jsonl(Q / "cell2" / f"lane-{lane}" / "violations.jsonl"):
            if v.get("counted") and v["rule"] != "R11":
                flagged[v["key"]].add(v["rule"])
        res = {r["key"]: r for r in read_jsonl(res_f)}
        cnt = defaultdict(Counter)
        wkc = Counter()
        for it in read_jsonl(plan_f):
            r = res.get(it["key"])
            for rule in it["rules"]:
                c = cnt[rule]
                c["candidates"] += 1
                if r is None:
                    c["pending"] += 1
                    continue
                v = r["verdicts"].get(rule)
                c[v] += 1
                if v == "holds":
                    c["holds_flagged" if it["key"] in flagged else "holds_not_flagged"] += 1
                    hits.append({"lane": lane, "class": rule, "key": it["key"],
                                 "first": it["first"], "flagged_rules": sorted(flagged.get(
                                     it["key"], ())),
                                 "reason": {o: x.get("reason") for o, x in
                                            r["results"][rule].items()}})
            for k in (r or {}).get("b_within_error_kinds", []):
                wkc[k] += 1
        for rule in CLASSES:
            c = cnt[rule]
            table.append({"lane": lane, "class": rule, "candidates": c["candidates"],
                          "rule_holds": c["holds"], "rule_holds_flagged_cell2": c["holds_flagged"],
                          "rule_holds_not_flagged": c["holds_not_flagged"],
                          "rule_error": c["rule-error"], "does_not_hold": c["does-not-hold"],
                          "pending": c["pending"]})
        for k, n in sorted(wkc.items()):
            wk.append({"lane": lane, "within_error_kind": k, "orders": n})
    if table:
        with (out / "reach-sweep.csv").open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(table[0]))
            w.writeheader()
            w.writerows(table)
        with (out / "reach-within-errors.csv").open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=["lane", "within_error_kind", "orders"])
            w.writeheader()
            w.writerows(wk)
        write_jsonl(out / "reach-hits.jsonl", hits)
        rep["step2"] = table
    # check 3
    rr = list(read_jsonl(out / "step3" / "replay.jsonl"))
    if rr:
        with (out / "replay.csv").open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["flag_id", "group", "wkt_a", "wkt_b", "pinned_left", "pinned_right",
                        "pinned_differ", "geosmain_left", "geosmain_right", "geosmain_differ",
                        "pinned_error", "geosmain_error"])
            for r in rr:
                p, f = r["servers"]["pinned"], r["servers"]["fix"]
                w.writerow([r["flag_id"], r["group_rule_sub"], r["wkt_a"], r["wkt_b"],
                            p.get("left"), p.get("right"), p.get("sides_differ"), f.get("left"),
                            f.get("right"), f.get("sides_differ"), p.get("error"), f.get("error")])
        rep["step3"] = {"representatives": len(rr)}
    (out / "report.json").write_text(json.dumps(rep, indent=1, default=str), encoding="utf-8")
    print(json.dumps(rep, indent=1, default=str), flush=True)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["plan", "report", "b-errors", "reach", "replay"])
    ap.add_argument("--out", default=str(D / "q2post"))
    ap.add_argument("--work", default="/work")
    ap.add_argument("--lane", type=int, default=0)
    ap.add_argument("--smoke", action="store_true")
    a = ap.parse_args(argv)
    return {"plan": cmd_plan, "report": cmd_report, "b-errors": cmd_b_errors,
            "reach": cmd_reach, "replay": cmd_replay}[a.cmd](a)


if __name__ == "__main__":
    raise SystemExit(main())

"""Q2 case extraction over a run root (one lane or more).

usage: python -m scc_q2.extract --run-root /runs --match-root /matchroot --out /out
                                --run-label run1 [--seeds 'lane-2/*']

Input: every discrepancy record that the matcher's matches.csv (any matches.csv under the match
root) gives verdict Q2 or unreproduced. Other verdicts are excluded and counted. A crash record
with one of those verdicts has no query pair and is written as a failure.

Per seed: the tables are rebuilt once on the pinned server (scc_match.pg.rebuild: byte check,
logged index type); the ST_Normalize hex EWKB of every row is read once.
Per record:
  3a  both COUNT queries replayed, each in a fresh session with Spatter's enable_seqscan flag
      at that point (scc_match.seedio): counts differ -> reproduced, else unreproduced.
  3b  both rewritten COUNT(*) -> a1.id, a2.id (only for the recognised Spatter shape, any
      predicate) and replayed the same way; the id-row count must equal the COUNT value. The
      disagreeing pairs are the multiset symmetric difference of ordered (a1.id, a2.id), with
      side and multiplicity.
Anything that cannot be carried through is a failure with stage and reason, never dropped.
Writes records.jsonl and, via dedupe.write_outputs, cases.csv, case-pairs.csv, failures.csv,
summary.json.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
import traceback
from collections import Counter, defaultdict
from pathlib import Path

from scc_match import pg, seedio

from . import dedupe

PRED = re.compile(r"\bON\s+ST_(\w+)\(\s*a1\.geom\s*,\s*a2\.geom", re.I)
# Spatter's query shape (its Tester.py): SELECT COUNT(*) FROM tN As a1 <join> tN As a2 ON <pred>
# WHERE <cond>;  The rewrite is applied only when the text has exactly this shape.
SHAPE = re.compile(r"^SELECT\s+COUNT\(\*\)\s+FROM\s+(t\d+)\s+As\s+a1\s+"
                   r"((?:(?:LEFT|RIGHT|FULL)(?:\s+OUTER)?\s+|INNER\s+)?JOIN)\s+(t\d+)\s+As\s+a2"
                   r"\s+ON\s+(.+?)\s+WHERE\s+(.+?);?\s*$", re.I | re.S)


def rewrite(q: str) -> str:
    if q.count("COUNT(*)") != 1 or not SHAPE.match(q.strip()):
        raise ValueError("query is not Spatter's SELECT COUNT(*) self-join shape")
    return q.replace("COUNT(*)", "a1.id, a2.id", 1)


def count_of(rows):
    if not rows or len(rows) != 1 or len(rows[0]) != 1:
        raise ValueError(f"COUNT returned {rows!r}")
    return int(rows[0][0])


def spatter_count(res) -> int | None:
    m = re.fullmatch(r"\[\((\d+),\)\]", str(res or "").strip())
    return int(m.group(1)) if m else None


def read_matches(match_root: Path) -> dict:
    out = {}
    for f in sorted(match_root.rglob("matches.csv")):
        with f.open(newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                out[(r["seed"], r["record"])] = r
    return out


def normalised_rows(name: str) -> tuple[dict, list[str]]:
    """id -> sorted [[valid, ST_Normalize hex EWKB]] of the rebuilt table, plus notes."""
    by_id, notes = defaultdict(list), []
    sql = (f"SELECT id, valid, upper(encode(ST_AsEWKB(ST_Normalize(geom)), 'hex')) "
           f"FROM {name} ORDER BY ctid")
    with pg.connect("pinned") as c:
        try:
            rows = c.execute(sql).fetchall()
        except Exception as exc:  # noqa: BLE001 - fall back row by row
            notes.append(f"{name}: ST_Normalize over the table failed ({type(exc).__name__}); "
                         "row by row, raw bytes where it fails")
            rows = []
            for ctid, i, v, h in c.execute(f"SELECT ctid::text, id, valid, "
                                           f"upper(encode(ST_AsEWKB(geom), 'hex')) "
                                           f"FROM {name} ORDER BY ctid").fetchall():
                try:
                    n = c.execute(f"SELECT upper(encode(ST_AsEWKB(ST_Normalize(geom)), 'hex')) "
                                  f"FROM {name} WHERE ctid = %s::tid", (ctid,)).fetchone()[0]
                except Exception:  # noqa: BLE001
                    n = None if h is None else "RAW:" + h
                rows.append((i, v, n))
    for i, v, h in rows:
        by_id[i].append([v, h])
    return {k: sorted(v, key=lambda x: (str(x[0]), x[1] or "")) for k, v in by_id.items()}, notes


def replay(rec: dict, norm_tabs: dict) -> dict:
    q1, q2 = rec["json"]["query1"], rec["json"]["query2"]
    s1 = rec.get("q1_stmt", {}).get("seqscan_off_before", True)
    s2 = rec.get("q2_stmt", {}).get("seqscan_off_before", True)
    out = {"seqscan_off": [s1, s2], "pairs": []}
    sp = [spatter_count(rec["json"].get("res1")), spatter_count(rec["json"].get("res2"))]
    out["spatter_counts"] = sp

    def fail(stage, reason):
        return {**out, "status": "failure", "stage": stage, "reason": reason}

    r1, r2 = pg.run_session("pinned", q1, s1), pg.run_session("pinned", q2, s2)
    if r1["crash"] or r2["crash"]:
        return fail("3a", "a COUNT query crashed the pinned server on replay "
                    f"({r1['error'] or 'ok'}; {r2['error'] or 'ok'})")
    if not (r1["ok"] and r2["ok"]):
        return {**out, "status": "unreproduced", "stage": "3a",
                "reason": f"a COUNT query failed on rebuild ({r1['error'] or 'ok'}: "
                          f"{(r1['message'] or '')[:200]}; {r2['error'] or 'ok'}: "
                          f"{(r2['message'] or '')[:200]})"}
    c1, c2 = count_of(r1["rows"]), count_of(r2["rows"])
    out["counts"] = [c1, c2]
    out["counts_equal_spatter"] = (sp == [c1, c2]) if None not in sp else None
    if c1 == c2:
        return {**out, "status": "unreproduced", "stage": "3a",
                "reason": f"counts equal on rebuild ({c1})"}
    try:
        iq1, iq2 = rewrite(q1), rewrite(q2)
    except ValueError as exc:
        return fail("3b-rewrite", str(exc))
    i1, i2 = pg.run_session("pinned", iq1, s1), pg.run_session("pinned", iq2, s2)
    if not (i1["ok"] and i2["ok"]):
        return fail("3b-id-query", f"an id query failed ({i1['error'] or 'ok'}: "
                    f"{(i1['message'] or '')[:200]}; {i2['error'] or 'ok'}: "
                    f"{(i2['message'] or '')[:200]})")
    if len(i1["rows"]) != c1 or len(i2["rows"]) != c2:
        return fail("3b-id-count", f"id rows ({len(i1['rows'])}, {len(i2['rows'])}) differ "
                    f"from the COUNT values ({c1}, {c2})")
    m1, m2 = Counter(map(tuple, i1["rows"])), Counter(map(tuple, i2["rows"]))
    diff = [(p, "query1", n) for p, n in (m1 - m2).items()] + \
           [(p, "query2", n) for p, n in (m2 - m1).items()]
    if not diff:
        return fail("3b-diff", "id rows agree as multisets although the counts differ")
    for (a, b), side, n in sorted(diff, key=lambda d: (str(d[0][0]), str(d[0][1]), d[1])):
        out["pairs"].append({"a1_id": a, "a2_id": b, "side": side, "multiplicity": n,
                             "t0_a1": norm_tabs["t0"].get(a, []),
                             "t0_a2": norm_tabs["t0"].get(b, []),
                             "t1_a1": norm_tabs["t1"].get(a, []),
                             "t1_a2": norm_tabs["t1"].get(b, [])})
    return {**out, "status": "reproduced", "stage": "3b",
            "reason": f"{len(diff)} disagreeing pair(s)"}


def do_seed(folder: Path, root: Path, matches: dict, run_label: str, fh, excluded: Counter,
            notes: list) -> list[dict]:
    sid = str(folder.relative_to(root)).replace("\\", "/") or folder.name
    seed = seedio.read_seed(folder)
    log = seedio.parse_log(seed["result_log"] or "")
    seedio.link(seed, log)
    oracle = (seed["summary"] or {}).get("oracle") or ""
    todo = []
    for rec in seed["records"]:
        m = matches.get((sid, rec["record"]))
        if m is None:
            todo.append((rec, None))
        elif m["verdict"] in ("Q2", "unreproduced"):
            todo.append((rec, m))
        else:
            excluded[f"{m['kind']}:{m['verdict']}"] += 1
    out, norm_tabs, seed_err = [], None, None
    if todo:
        try:
            pg.rebuild("pinned", seed["t0"], seed["t1"], log["index_types"])
            n0, nn0 = normalised_rows("t0")
            n1, nn1 = normalised_rows("t1")
            norm_tabs = {"t0": n0, "t1": n1}
            notes += [f"{sid}: {n}" for n in nn0 + nn1]
        except Exception as exc:  # noqa: BLE001
            seed_err = f"rebuild failed: {type(exc).__name__}: {str(exc)[:300]}"
    for rec, m in todo:
        t = time.monotonic()
        q1 = rec["json"].get("query1") or ""
        pm = PRED.search(q1)
        base = {"run": run_label, "seed": sid, "record": rec["record"], "induce": rec["induce"],
                "kind": rec["kind"], "predicate": pm.group(1) if pm else "?", "oracle": oracle,
                "known_issue": (m or {}).get("known_issue", ""),
                "matcher_verdict": (m or {}).get("verdict", ""),
                "link_error": rec.get("link_error", ""),
                "q1_norm": seedio.norm(q1), "q2_norm": seedio.norm(rec["json"].get("query2")
                                                                   or "")}
        if m is None:
            res = {"status": "failure", "stage": "input", "reason": "record has no row in "
                   "matches.csv (matcher incomplete or seed path differs)", "pairs": []}
        elif rec["kind"] != "discrepancy":
            res = {"status": "failure", "stage": "input", "reason": "crash record with "
                   f"verdict {m['verdict']}: no query pair to replay", "pairs": []}
        elif seed_err:
            res = {"status": "failure", "stage": "rebuild", "reason": seed_err, "pairs": []}
        else:
            try:
                res = replay(rec, norm_tabs)
            except Exception as exc:  # noqa: BLE001
                res = {"status": "failure", "stage": "exception",
                       "reason": f"{type(exc).__name__}: {str(exc)[:300]}", "pairs": [],
                       "traceback": traceback.format_exc()[-2000:]}
        r = {**base, **res, "seconds": round(time.monotonic() - t, 3)}
        fh.write(json.dumps(r, default=str) + "\n")
        fh.flush()
        print(f"{sid} {rec['record']} {r['predicate']}: {r['status']} [{r['stage']}] "
              f"{r['reason']}", flush=True)
        out.append(r)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-root", default="/runs")
    ap.add_argument("--match-root", default="/matchroot")
    ap.add_argument("--out", required=True)
    ap.add_argument("--run-label", required=True)
    ap.add_argument("--seeds", default=None, help="glob on seed folder paths")
    args = ap.parse_args(argv)
    root, out = Path(args.run_root), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    pg.ensure_work_db("pinned")
    version = pg.version("pinned")
    matches = read_matches(Path(args.match_root))
    seeds = sorted({p.parent for p in root.rglob("log.tar.gz")
                    if (p.parent / "t0.csv").exists() and (p.parent / "t1.csv").exists()})
    if args.seeds:
        seeds = [p for p in seeds if p.match(args.seeds)]
    records, excluded, notes = [], Counter(), []
    with (out / "records.jsonl").open("w", encoding="utf-8") as fh:
        for s in seeds:
            records += do_seed(s, root, matches, args.run_label, fh, excluded, notes)
    secs = time.time() - t0
    summary = dedupe.write_outputs(out, records, {
        "run": args.run_label, "run_root": str(root), "seeds_glob": args.seeds,
        "seed_folders": len(seeds), "matches_rows_read": len(matches),
        "excluded_by_matcher_verdict": dict(excluded), "notes": notes,
        "pinned_version": version, "seconds": round(secs, 1),
        "records_per_second": round(len(records) / secs, 3) if secs else None})
    print(json.dumps({k: summary[k] for k in ("records", "reproduced", "unreproduced",
                                              "failures", "cases", "seconds",
                                              "records_per_second")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

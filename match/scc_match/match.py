"""Apply the matching rules to every flagged case of a run root.

usage: python -m scc_match.match --run-root /runs --out /data/<name> [--seeds GLOB]

A seed folder is any folder under the run root holding t0.csv, t1.csv and log.tar.gz. Writes
<out>/matches.csv (seed, record, kind, verdict, reason, deciding_pair, then extra columns),
<out>/matches-summary.json and <out>/matches-details.jsonl.

Verdicts
- crash record (rule A): A | unreproduced | Q2 | error
- discrepancy record: crash-induced (query1 or query2 crashed, from the result log; attributed
  to that crash) | B | unreproduced (the count discrepancy does not reproduce on the rebuilt
  pinned tables) | Q2 | error
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
import traceback
from collections import Counter
from pathlib import Path

from . import pg, seedio

PRED = re.compile(r"\bON\s+ST_(\w+)\(\s*a1\.geom\s*,\s*a2\.geom")


def find_seeds(root: Path, pattern: str | None) -> list[Path]:
    out = sorted({p.parent for p in root.rglob("log.tar.gz")
                  if (p.parent / "t0.csv").exists() and (p.parent / "t1.csv").exists()})
    if pattern:
        out = [p for p in out if p.match(pattern)]
    return out


class Rebuilt:
    """Rebuild a seed's tables on a target once."""

    def __init__(self, seed: dict, index_types: dict):
        self.seed, self.index_types, self.done = seed, index_types, set()

    def on(self, target: str) -> None:
        if target not in self.done:
            pg.rebuild(target, self.seed["t0"], self.seed["t1"], self.index_types)
            self.done.add(target)


def rule_a(rec: dict, rb: Rebuilt) -> dict:
    stmt = rec["json"].get("crash") or ""
    seqscan = rec["stmt"]["seqscan_off_before"] if rec.get("stmt") else True
    is_select = seedio.norm(stmt).upper().startswith("SELECT")
    runs = {}
    for tgt in ("pinned", "before", "fix"):
        rb.on(tgt)
        r = pg.run_session(tgt, stmt, seqscan, fetch=True, rollback=not is_select)
        runs[tgt] = {k: r[k] for k in ("ok", "crash", "error", "message", "recovery_s")}
        if tgt == "pinned" and not r["crash"]:
            break
    c = {t: runs[t]["crash"] for t in runs}
    phase = "query" if is_select else "setup"
    if not c["pinned"]:
        verdict, reason = "unreproduced", f"no crash on pinned ({runs['pinned']['error'] or 'ok'})"
    elif c["before"] and not c["fix"]:
        verdict, reason = "A", "crash on pinned and before-fix, none on fix"
    else:
        verdict = "Q2"
        reason = (f"crash on pinned; before-fix {'crash' if c['before'] else 'no crash'}, "
                  f"fix {'crash' if c['fix'] else 'no crash'}")
    return {"verdict": verdict, "reason": f"{reason} [{phase}, seqscan_off={seqscan}]",
            "replays": runs}


def rule_b(rec: dict, pred: str, rb: Rebuilt, seed: dict) -> dict:
    from . import r3
    q1, q2 = rec["json"]["query1"], rec["json"]["query2"]
    s1 = rec.get("q1_stmt", {}).get("seqscan_off_before", True)
    s2 = rec.get("q2_stmt", {}).get("seqscan_off_before", True)
    rb.on("pinned")
    r1, r2 = pg.run_session("pinned", q1, s1), pg.run_session("pinned", q2, s2)
    detail = {"count1": r1["rows"], "count2": r2["rows"], "count_errors": [r1["message"],
                                                                         r2["message"]]}
    if not (r1["ok"] and r2["ok"]):
        return {"verdict": "unreproduced", "reason": "3a: a count query failed on rebuild "
                f"({r1['error'] or 'ok'}; {r2['error'] or 'ok'})", **detail}
    if r1["rows"] == r2["rows"]:
        return {"verdict": "unreproduced", "reason": f"3a: counts equal on rebuild "
                f"({r1['rows']})", **detail}
    i1 = pg.run_session("pinned", q1.replace("COUNT(*)", "a1.id, a2.id"), s1)
    i2 = pg.run_session("pinned", q2.replace("COUNT(*)", "a1.id, a2.id"), s2)
    if not (i1["ok"] and i2["ok"]):
        return {"verdict": "Q2", "reason": "3b: an id query failed "
                f"({i1['error'] or 'ok'}; {i2['error'] or 'ok'})", **detail}
    c1, c2 = Counter(map(tuple, i1["rows"])), Counter(map(tuple, i2["rows"]))
    diff = sorted(set((c1 - c2) + (c2 - c1)), key=lambda p: (p[0] is None, p))
    detail["disagreeing_pairs"] = [list(p) for p in diff]
    tables = {"t0": seed["t0"], "t1": seed["t1"]}
    tried, best = [], None
    with pg.connect("pinned") as conn:
        for p in diff:
            if None in p:
                continue
            for tname, rows in tables.items():
                ga = [h for i, v, h in rows if i == p[0] and v is True and h]
                gb = [h for i, v, h in rows if i == p[1] and v is True and h]
                for ha in ga:
                    for hb in gb:
                        res = r3.pair_rule(conn, ha, hb, pred)
                        t = {"pair": list(p), "table": tname, "accepted": res["accepted"],
                             "step": res["step"], "reason": res["reason"]}
                        tried.append(t)
                        if res["accepted"]:
                            detail["tried"] = tried
                            detail["deciding"] = res
                            return {"verdict": "B", "reason": "3a-3d hold",
                                    "deciding_pair": f"{p[0]},{p[1]}@{tname}", **detail}
                        if best is None or (t["step"] == "3d" and best["step"] != "3d"):
                            best = t
    detail["tried"] = tried
    if not diff:
        why = "3b: no disagreeing id pair"
    elif not tried:
        why = "3c: no disagreeing pair has two valid rows in t0 or t1"
    else:
        why = f"{best['step']}: {best['reason']} (e.g. {best['pair'][0]},{best['pair'][1]}@" \
              f"{best['table']}; {len(tried)} pair-table checks)"
    return {"verdict": "Q2", "reason": why, **detail}


def match_seed(folder: Path, root: Path, with_known: bool) -> list[dict]:
    seed = seedio.read_seed(folder)
    sid = str(folder.relative_to(root)).replace("\\", "/") or folder.name
    if not seed["records"]:
        return []
    log = seedio.parse_log(seed["result_log"] or "")
    seedio.link(seed, log)
    rb = Rebuilt(seed, log["index_types"])
    ins_err = seedio.insert_errors(log["statements"])
    out = []
    for rec in seed["records"]:
        row = {"seed": sid, "record": rec["record"], "kind": rec["kind"], "verdict": None,
               "reason": None, "deciding_pair": "", "predicate": "", "known_issue": "",
               "cause_type": "", "crash_induced": "", "attributed_to": "",
               "link_error": rec.get("link_error", "")}
        detail = {}
        try:
            if rec["kind"] == "crash":
                m = PRED.search(rec["json"].get("crash") or "")
                row["predicate"] = m.group(1) if m else ""
                detail = rule_a(rec, rb)
            else:
                m = PRED.search(rec["json"]["query1"])
                pred = m.group(1) if m else "?"
                row["predicate"] = pred
                crashed = bool(rec.get("crashed"))
                row["crash_induced"] = crashed
                if crashed:
                    att = [a or "unlinked" for a in rec.get("attributed_to", [])]
                    row["attributed_to"] = ";".join(att)
                    detail = {"verdict": "crash-induced",
                              "reason": "query" + "/".join(
                                  "1" if i == rec["q1_stmt"]["i"] else "2"
                                  for i in rec["crashed"]) + " crashed in the result log; "
                              f"attributed to {row['attributed_to']}"}
                elif pred not in ("Contains", "Within"):
                    detail = {"verdict": "Q2", "reason": f"predicate {pred}, not Contains or "
                                                         f"Within"}
                else:
                    detail = rule_b(rec, pred, rb, seed)
                if with_known:
                    from . import known
                    rb.on("pinned")
                    s_after = rec.get("q2_stmt", {}).get("seqscan_off_after", True)
                    k = known.is_known_issue(rec["json"], ins_err, s_after)
                    row["known_issue"], row["cause_type"] = k["known_issue"], k["cause_type"]
                    detail["known"] = k
        except Exception as exc:  # noqa: BLE001
            detail = {"verdict": "error", "reason": f"{type(exc).__name__}: {str(exc)[:300]}",
                      "traceback": traceback.format_exc()[-3000:]}
        row["verdict"], row["reason"] = detail.get("verdict"), detail.get("reason")
        row["deciding_pair"] = detail.get("deciding_pair", "")
        out.append({"row": row, "detail": detail})
        print(f"{sid} {rec['record']} {rec['kind']}: {row['verdict']} - {row['reason']}"
              + (f" [known_issue={row['known_issue']}]" if row["known_issue"] else ""),
              flush=True)
    # crash-induced discrepancies carry their crash's verdict in the reason
    by_rec = {o["row"]["record"]: o["row"]["verdict"] for o in out if o["row"]["kind"] == "crash"}
    for o in out:
        r = o["row"]
        if r["verdict"] == "crash-induced" and r["attributed_to"]:
            r["reason"] += " (" + ";".join(f"{a}: {by_rec.get(a, '?')}"
                                           for a in r["attributed_to"].split(";")) + ")"
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-root", default="/runs")
    ap.add_argument("--out", required=True)
    ap.add_argument("--seeds", default=None, help="glob on seed folder paths")
    ap.add_argument("--no-known-issue", action="store_true")
    args = ap.parse_args(argv)
    root, out = Path(args.run_root), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    for t in ("pinned", "before", "fix"):
        pg.ensure_work_db(t)
    versions = {t: pg.version(t) for t in ("pinned", "before", "fix")}
    seeds = find_seeds(root, args.seeds)
    rows = []
    with (out / "matches-details.jsonl").open("w", encoding="utf-8") as fh:
        for s in seeds:
            for o in match_seed(s, root, not args.no_known_issue):
                rows.append(o["row"])
                fh.write(json.dumps({**o["row"], "detail": o["detail"]}, default=str) + "\n")
    cols = ["seed", "record", "kind", "verdict", "reason", "deciding_pair", "predicate",
            "known_issue", "cause_type", "crash_induced", "attributed_to", "link_error"]
    with (out / "matches.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    summary = {
        "run_root": str(root), "seed_folders": len(seeds),
        "records": len(rows),
        "by_kind_verdict": dict(Counter(f"{r['kind']}:{r['verdict']}" for r in rows)),
        "family_A_cases": [f"{r['seed']}/{r['record']}" for r in rows if r["verdict"] == "A"],
        "family_B_cases": [f"{r['seed']}/{r['record']}" for r in rows if r["verdict"] == "B"],
        "detected": {"A": any(r["verdict"] == "A" for r in rows),
                     "B": any(r["verdict"] == "B" for r in rows)},
        "known_issue": dict(Counter(r["known_issue"] for r in rows if r["kind"] == "discrepancy")),
        "link_errors": [f"{r['seed']}/{r['record']}: {r['link_error']}" for r in rows
                        if r["link_error"]],
        "errors": [f"{r['seed']}/{r['record']}: {r['reason']}" for r in rows
                   if r["verdict"] == "error"],
        "versions": versions, "seconds": round(time.time() - t0, 1),
    }
    (out / "matches-summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

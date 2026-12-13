"""Rule validation runner (run before the reach and sees steps).

  python -m scc_ledger.validate smoke  --out /out          one known positive per rule
  python -m scc_ledger.validate run    --out /out          every rule on every input, reruns,
                                                            report
  python -m scc_ledger.validate finish --out /out          reruns and report after shards
  python -m scc_ledger.validate report --out /out
  python -m scc_ledger.validate recheck --out /out --sets A,neg:O2 [--rule R] [--sample n]
                                         [--seed s] [--name tag] [--shard i/n]

Inputs: /out/inputs/known.jsonl and /out/inputs/negatives.jsonl (scc_ledger/sets.py).
Inputs are evaluated once per normalised unordered input (forms.norm_key); each rule runs in
both argument orders; an input holds when one order holds, is a rule error when no order
holds and one errs. A row holds when one of its candidates holds (same tie rule). Rule A is
reported twice: "A-bare" (calls on the bare pair) and "A-wrapped" (with the ForceCollection
wraps). Writes results-<shard>.jsonl (resumable; `run --shard i/n --no-finish` per lane,
then `finish`), reruns.jsonl, confusion.csv, summary.json; a file
STOP in --out stops between inputs (exit 3).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
import sys
import time
from collections import Counter, defaultdict
from fractions import Fraction
from pathlib import Path

import shapely

from . import db, forms
from .rules import RULES, exact_on, run_rule

COLS = ["A-bare", "A-wrapped", "Crash1594", "B", "V1", "O1", "O2", "N2", "N1"]
OWN = {"A": ["A-wrapped", "A-bare"], "Crash1594": ["Crash1594"], "B": ["B"], "V1": ["V1"],
       "O1": ["O1"], "O2": ["O2"], "N2": ["N2"], "N1": ["N1"]}


def jdump(o) -> str:
    return json.dumps(o, default=str, ensure_ascii=False, separators=(",", ":"))


def read_jsonl(p: Path) -> list[dict]:
    out = []
    if p.exists():
        for line in p.open(encoding="utf-8"):
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return out


def combine(vs: list[str]) -> str:
    if "holds" in vs:
        return "holds"
    if "rule-error" in vs:
        return "rule-error"
    return "does-not-hold"


def evaluate_input(cand: dict, rules: list[str]) -> dict:
    """Every rule in `rules`, both orders, on one candidate."""
    a, b, fmt = cand["a"], cand["b"], cand["fmt"]
    out = {"key": cand["key"], "fmt": fmt, "rules": {}, "verdicts": {}}
    for rule in rules:
        t0 = time.perf_counter()
        per = {}
        for o, (x, y) in (("ab", (a, b)), ("ba", (b, a))):
            if rule == "A" and o == "ba" and all(
                    per["ab"][m]["verdict"] == "holds" for m in ("bare", "wrapped")):
                skip = {"verdict": "not-run", "reason": "order ab holds in both modes",
                        "evidence": {}}
                per[o] = {"bare": skip, "wrapped": skip}
                continue
            per[o] = run_rule(rule, x, y, fmt)
        if rule == "A":
            for mode in ("bare", "wrapped"):
                out["verdicts"][f"A-{mode}"] = combine([per[o][mode]["verdict"] for o in per])
        else:
            out["verdicts"][rule] = combine([per[o]["verdict"] for o in per])
        out["rules"][rule] = {"orders": per, "seconds": round(time.perf_counter() - t0, 3)}
    return out


def read_results(out: Path) -> dict:
    res = {}
    for f in sorted(out.glob("results*.jsonl")):
        for r in read_jsonl(f):
            res[r["key"]] = r
    return res


def load_inputs(out: Path) -> list[dict]:
    rows = read_jsonl(out / "inputs/known.jsonl") + read_jsonl(out / "inputs/negatives.jsonl")
    return rows


def distinct_candidates(rows: list[dict]) -> dict:
    cands = {}
    for r in rows:
        for c in r["candidates"]:
            k = c.get("key") or hashlib.sha256((c["a"] + ":" + c["b"]).encode()).hexdigest()[:24]
            c["key"] = k
            cands.setdefault(k, c)
    return cands


# --- O2 exact recheck ----------------------------------------------------------------------------

# _on_segment, _ring_contains_or_touches and exact_on live in rules.py (one definition,
# also used by rule O2 itself).


def o2_exact(cand: dict, rec: dict) -> dict:
    out = {}
    for o, r in rec["rules"]["O2"]["orders"].items():
        if r["verdict"] != "holds":
            continue
        w = r["evidence"]["witness"]
        x1, y1, x2, y2 = (Fraction(float(v)) for v in w[:4])
        mid = ((x1 + x2) / 2, (y1 + y2) / 2)
        second = cand["b"] if o == "ab" else cand["a"]
        g = forms.parse(second, cand["fmt"])
        on = exact_on(mid, g)
        out[o] = {"midpoint": [str(mid[0]), str(mid[1])], "float_midpoint": w[4:6],
                  "exact_midpoint_equals_float": (Fraction(float(w[4])), Fraction(float(w[5])))
                  == mid, "on_b_exact": on, "distance_positive_exact": not on}
    return out


# --- commands ------------------------------------------------------------------------------------

def setup_all() -> dict:
    return {t: db.setup(t) for t in ("pinned", "before", "fix")}


def cmd_smoke(a) -> int:
    out = Path(a.out)
    versions = setup_all()
    rows = read_jsonl(out / "inputs/known.jsonl")
    picks = {}
    for r in rows:
        if r["set"] in RULES and r["set"] not in picks and r["candidates"]:
            if a.prefer and r["set"] in a.prefer and r["row"] != a.prefer[r["set"]]:
                continue
            picks[r["set"]] = r
    res = {"versions": versions, "rows": {}}
    ok = True
    for s in RULES:
        r = picks.get(s)
        if r is None:
            res["rows"][s] = {"error": "no row"}
            ok = False
            continue
        c = r["candidates"][0]
        c.setdefault("key", "smoke")
        ev = evaluate_input(c, [s])
        own = {k: ev["verdicts"][k] for k in OWN[s]}
        res["rows"][s] = {"row": r["row"], "side": c["side"], "verdicts": own, "detail": ev}
        good = all(v == "holds" for k, v in own.items() if k != "A-bare")
        ok &= good
        print(f"{s}: {r['row']} side {c['side']}: {own}", flush=True)
    (out / "smoke.json").write_text(jdump(res), encoding="utf-8")
    print("SMOKE", "OK" if ok else "NOT OK", flush=True)
    return 0 if ok else 1


def cmd_run(a) -> int:
    out = Path(a.out)
    versions = setup_all()
    (out / "versions.json").write_text(json.dumps(versions, indent=1), encoding="utf-8")
    rows = load_inputs(out)
    cands = distinct_candidates(rows)
    order, seen = [], set()
    for r in rows:  # known first, then negatives, in file order
        for c in r["candidates"]:
            if c["key"] not in seen:
                seen.add(c["key"])
                order.append(c["key"])
    done = set(read_results(out))
    si, sn = (int(x) for x in a.shard.split("/"))
    todo = [k for i, k in enumerate(order) if k not in done and i % sn == si]
    print(f"run: {len(rows)} rows, {len(cands)} distinct inputs, {len(todo)} to evaluate",
          flush=True)
    t0 = time.time()
    with (out / f"results-{si}.jsonl").open("a", encoding="utf-8") as fh:
        for i, k in enumerate(todo, 1):
            if (out / "STOP").exists():
                print("STOP file found", flush=True)
                return 3
            rec = evaluate_input(cands[k], RULES)
            fh.write(jdump(rec) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
            if i % 10 == 0 or i == len(todo):
                print(f"[{i}/{len(todo)}] {time.time() - t0:.0f} s; last {k}: "
                      f"{rec['verdicts']}", flush=True)
    if a.no_finish:
        return 0
    reruns(out, rows, cands)
    return report(out)


def cmd_finish(a) -> int:
    out = Path(a.out)
    setup_all()
    rows = load_inputs(out)
    cands = distinct_candidates(rows)
    reruns(out, rows, cands)
    return report(out)


def cmd_recheck(a) -> int:
    """Selected rules on the distinct inputs of selected sets (rechecks). Each input runs
    its sets' own rules (neg:<R> -> R) or --rule; --sample n draws n inputs with --seed.
    Writes results-<name>-<shard>.jsonl (resumable)."""
    out = Path(a.out)
    setup_all()
    rows = load_inputs(out)
    cands = distinct_candidates(rows)
    sets = [s for s in a.sets.split(",") if s]
    want, member = {}, defaultdict(list)
    for r in rows:
        if r["set"] not in sets:
            continue
        rule = a.rule or (r["set"][4:] if r["set"].startswith("neg:") else r["set"])
        for c in r["candidates"]:
            lst = want.setdefault(c["key"], [])
            if rule not in lst:
                lst.append(rule)
            if r["set"] not in member[c["key"]]:
                member[c["key"]].append(r["set"])
    keys = list(want)
    if a.sample:
        keys = random.Random(a.seed).sample(sorted(keys), a.sample)
    si, sn = (int(x) for x in a.shard.split("/"))
    dest = out / f"results-{a.name}-{si}.jsonl"
    done = {r["key"] for r in read_jsonl(dest)}
    todo = [k for i, k in enumerate(keys) if i % sn == si and k not in done]
    print(f"recheck {a.name}: sets {sets}, {len(keys)} inputs, {len(todo)} to evaluate "
          f"(shard {a.shard})", flush=True)
    t0 = time.time()
    with dest.open("a", encoding="utf-8") as fh:
        for i, k in enumerate(todo, 1):
            if (out / "STOP").exists():
                print("STOP file found", flush=True)
                return 3
            rec = evaluate_input(cands[k], [x for x in RULES if x in want[k]])
            rec["sets"] = member[k]
            fh.write(jdump(rec) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
            print(f"[{i}/{len(todo)}] {time.time() - t0:.0f} s; {k}: {rec['verdicts']} "
                  f"{ {r: v['seconds'] for r, v in rec['rules'].items()} }", flush=True)
    return 0


def reruns(out: Path, rows: list[dict], cands: dict) -> None:
    res = read_results(out)
    done = {(r["key"], r["rule"]) for r in read_jsonl(out / "reruns.jsonl")}
    want = []  # (key, rule, why)
    for r in rows:
        # A-bare rejections of A positives are compared with E5 in the report, not rerun
        own = (["A-wrapped"] if r["set"] == "A" else OWN[r["set"]]) if r["set"] in OWN \
            else OWN[r["rule"]]
        for c in r["candidates"]:
            rec = res.get(c["key"])
            if rec is None:
                continue
            for col in own:
                v = rec["verdicts"][col]
                known = not r["set"].startswith("neg:")
                if (known and v != "holds") or (not known and v == "holds"):
                    want.append((c["key"], col.split("-")[0],
                                 "rejected known positive" if known else "accepted negative"))
        if r["set"] in ("O2", "neg:O2"):
            for c in r["candidates"]:
                rec = res.get(c["key"])
                if rec and rec["verdicts"]["O2"] == "holds":
                    want.append((c["key"], "O2-exact", "O2 exact witness recheck"))
    seen = set()
    with (out / "reruns.jsonl").open("a", encoding="utf-8") as fh:
        for k, rule, why in want:
            if (k, rule) in done or (k, rule) in seen:
                continue
            seen.add((k, rule))
            if rule == "O2-exact":
                r2 = {"key": k, "rule": rule, "why": why, "exact": o2_exact(cands[k], res[k])}
            else:
                ev = evaluate_input(cands[k], [rule])
                r2 = {"key": k, "rule": rule, "why": why, "first": {
                    c: res[k]["verdicts"][c] for c in ev["verdicts"]},
                    "rerun": ev["verdicts"], "detail": ev["rules"][rule]}
                r2["same"] = r2["first"] == r2["rerun"]
            fh.write(jdump(r2) + "\n")
            fh.flush()
            print(f"rerun {rule} {k} ({why}): {r2.get('rerun') or r2.get('exact')}", flush=True)


def report(out: Path) -> int:
    rows = load_inputs(out)
    distinct_candidates(rows)
    res = read_results(out)
    table = []
    missing = 0
    for s in list(OWN) + [f"neg:{r}" for r in RULES]:
        rs = [r for r in rows if r["set"] == s]
        for col in COLS:
            rowv, dist = Counter(), {}
            for r in rs:
                vs = [res[c["key"]]["verdicts"][col] for c in r["candidates"]
                      if c["key"] in res]
                if len(vs) < len(r["candidates"]):
                    missing += 1
                    continue
                v = combine(vs) if vs else "no-candidate"
                rowv[v] += 1
                dist[r.get("key") or r["row"]] = v
            dv = Counter(dist.values())
            table.append({"set": s, "rule": col, "rows": len(rs),
                          "rows_holds": rowv["holds"], "rows_does_not_hold": rowv["does-not-hold"],
                          "rows_rule_error": rowv["rule-error"], "distinct": len(dist),
                          "distinct_holds": dv["holds"], "distinct_does_not_hold":
                          dv["does-not-hold"], "distinct_rule_error": dv["rule-error"]})
    with (out / "confusion.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(table[0]))
        w.writeheader()
        w.writerows(table)
    # A against E5
    e5 = Counter()
    for r in rows:
        if r["set"] != "A":
            continue
        rec = res.get(r["candidates"][0]["key"])
        if not rec:
            continue
        vals = (r["source"].get("e5") or {}).get("before", {}).get("values") or "{}"
        try:
            v = json.loads(vals)
        except json.JSONDecodeError:
            v = {}
        bare_e5 = any(val == "CRASH" and "ForceCollection" not in k for k, val in v.items())
        e5[(f"e5_bare={bare_e5}", f"A-bare={rec['verdicts']['A-bare']}",
            f"A-wrapped={rec['verdicts']['A-wrapped']}")] += 1
    rr = read_jsonl(out / "reruns.jsonl")
    summary = {"rows_missing_results": missing, "results": len(res),
               "a_vs_e5": {" ".join(k): v for k, v in sorted(e5.items())},
               "reruns": dict(Counter((r["rule"], r["why"], str(r.get("same", "")))
                                      for r in rr).most_common()) if rr else {},
               "reruns_by": [f"{r['rule']}|{r['why']}|same={r.get('same')}" for r in rr][:0]}
    summary["reruns"] = {" | ".join(k): v for k, v in Counter(
        (r["rule"], r["why"], f"same={r.get('same')}") for r in rr).items()}
    o2x = [r for r in rr if r["rule"] == "O2-exact"]
    summary["o2_exact"] = {"checked": len(o2x), "all_positive": sum(
        1 for r in o2x if all(v["distance_positive_exact"] for v in r["exact"].values()))}
    (out / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    for t in table:
        if t["rows"]:
            print(f"{t['set']:>14} {t['rule']:>10}: rows {t['rows_holds']}/{t['rows']} hold, "
                  f"{t['rows_rule_error']} err; distinct {t['distinct_holds']}/{t['distinct']}",
                  flush=True)
    print(json.dumps(summary, indent=1), flush=True)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["smoke", "run", "finish", "report", "recheck"])
    ap.add_argument("--sets", default="", help="recheck: comma-separated input sets")
    ap.add_argument("--rule", default="", help="recheck: run this rule instead of the sets' own")
    ap.add_argument("--sample", type=int, default=0, help="recheck: draw this many inputs")
    ap.add_argument("--seed", type=int, default=20261109, help="recheck: sample seed")
    ap.add_argument("--name", default="recheck", help="recheck: results file tag")
    ap.add_argument("--shard", default="0/1", help="i/n: inputs with index modulo n equal to i")
    ap.add_argument("--no-finish", action="store_true", help="run: skip reruns and report")
    ap.add_argument("--out", default="/out")
    ap.add_argument("--prefer", default="", help="SET=row,... rows to use in smoke")
    a = ap.parse_args(argv)
    a.prefer = dict(x.split("=", 1) for x in a.prefer.split(",") if x)
    if a.cmd == "smoke":
        return cmd_smoke(a)
    if a.cmd == "run":
        return cmd_run(a)
    if a.cmd == "finish":
        return cmd_finish(a)
    if a.cmd == "recheck":
        return cmd_recheck(a)
    return report(Path(a.out))


if __name__ == "__main__":
    sys.exit(main())

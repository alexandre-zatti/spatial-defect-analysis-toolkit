"""Build the rule-validation inputs: known positive sets and same-form negatives.

  python -I sets.py --out <validation dir>       (host, X's venv; reads X and D read-only)

Writes <out>/inputs/known.jsonl, <out>/inputs/negatives.jsonl, <out>/inputs/sets-summary.json.
One line per input row: {"set", "row", "source", "candidates": [{"side", "a", "b", "fmt"}],
"key"}. A row with several candidates (a Spatter row pair on t0 and on t1, or an id with
several stored rows) is accepted by a rule when the rule holds on one of them; the runner
records each. Geometries are passed on as stored (WKT for E3, hex EWKB for Spatter).

Known positive sets:
  A          X/runs/e3/triage/findings.json, rule "crash" (shrunk a, b); E5 per-key values kept
  Crash1594  D/pairs-run{1,2}-2026-11-07/lane-*/pairs.csv rows with crash != 0 (hex by key
             from evals.jsonl), with the sweep's A verdict
  B          findings.json rule R3 with EMPTY in a or b; pairs.csv rows with b_verdict = B
  V1         D/classify-2026-11-07/run2/evidence-joined.csv rows of cases classed V1 in
             classes-lead-2026-11-07.csv; candidates t0 (a1, a2) and t1 (a1, a2)
  O1, O2, N2 D/classify-2026-11-07/extra-hits/final.csv, final in {O1-line, O1-poly}, O2, N2
             (geometries from the Spatter dumps)
  N2         run-1 evidence rows of cases classed N2
  N1         evidence rows (both runs) of cases classed N1
Negatives: forms.FORM_DEFINITIONS, pools from E3 (lane*.sqlite pairs with no violation row, no
crash event, no harness exception) and the sweep (pairs.csv rows with n_violations = 0,
crash = 0, no error, b_verdict n/a or not-B), unordered and deduplicated by forms.norm_key,
known positive inputs removed, then 100 drawn per rule by random.Random(20261109).sample over
the pool sorted by key (a fresh generator per rule).
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import sqlite3
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path

import shapely

sys.path.insert(0, str(Path(__file__).resolve().parent))
import forms  # noqa: E402

csv.field_size_limit(10 ** 9)
X = Path(os.environ.get("SCC_X_DIR", "experiment"))
D = Path(os.environ.get("SCC_DATA_DIR", "data"))
RUNS = {"run1": ("pairs-run1-2026-11-07", "comparison-2026-11-07"),
        "run2": ("pairs-run2-2026-11-07", "comparison-arm2-2026-11-07")}
SEED = 20261109
N_NEG = 100
RULES = ["A", "Crash1594", "B", "V1", "O1", "O2", "N2", "N1"]


def jl(path: Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def cand_key(c: dict) -> str | None:
    try:
        return forms.norm_key(forms.parse(c["a"], c["fmt"]), forms.parse(c["b"], c["fmt"]))
    except Exception:  # noqa: BLE001
        return None


# --- sources ---------------------------------------------------------------------------------

def load_findings():
    d = json.load(open(X / "runs/e3/triage/findings.json", encoding="utf-8"))
    return d["findings"]


def load_e5() -> dict:
    out = defaultdict(dict)
    with open(X / "runs/e5-geos-fix/results.csv", newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            out[r["key"]][r["target"]] = {"crash": r["crash"], "values": r["values"]}
    return out


def load_pairs_rows():
    """All sweep rows: (run, lane, row dict)."""
    for run, (pdir, _) in RUNS.items():
        for lane in range(5):
            with open(D / pdir / f"lane-{lane}" / "pairs.csv", newline="",
                      encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    yield run, lane, r


def load_eval_hex(keys: set | None) -> dict:
    out = {}
    for run, (pdir, _) in RUNS.items():
        for lane in range(5):
            with open(D / pdir / f"lane-{lane}" / "evals.jsonl", encoding="utf-8") as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if keys is None or r["key"] in keys:
                        out[r["key"]] = (r["hex_a"], r["hex_b"])
    return out


class Dumps:
    def __init__(self):
        self.cache = {}

    def rows(self, run: str, seed: str, table: str, i: int) -> list[str]:
        k = (run, seed, table)
        if k not in self.cache:
            d = defaultdict(list)
            with open(D / RUNS[run][1] / seed / f"{table}.csv", newline="",
                      encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    if r["hexewkb"]:
                        d[int(r["id"])].append((r["valid"], r["hexewkb"]))
            self.cache[k] = d
        return self.cache[k].get(int(i), [])


def geoms_hex() -> dict:
    out = defaultdict(list)
    base = D / "classify-2026-11-07"
    for run in ("run1", "run2"):
        for lane in range(5):
            with open(base / run / f"lane-{lane}" / "geoms-hex.csv", newline="",
                      encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    out[(run, r["seed"], r["table"], r["id"])].append(r["hexewkb"])
    return out


# --- known positives --------------------------------------------------------------------------

def known_sets() -> list[dict]:
    rows = []
    fnd = load_findings()
    e5 = load_e5()
    for f in fnd:
        if f["rule"] == "crash":
            rows.append({"set": "A", "row": f"e3:{f['key_id']}",
                         "source": {"corpus": "E3", "finding": f["key_id"],
                                    "function": f["function"], "types": f["types_sig"],
                                    "e5": e5.get(f["key_id"], {})},
                         "candidates": [{"side": "e3", "a": f["a"], "b": f["b"],
                                         "fmt": "wkt"}]})
        if f["rule"] == "R3" and ("EMPTY" in f["a"] or "EMPTY" in f["b"]):
            rows.append({"set": "B", "row": f"e3:{f['key_id']}",
                         "source": {"corpus": "E3", "finding": f["key_id"],
                                    "function": f["function"], "sub": f["sub"],
                                    "orientation": f["orientation"]},
                         "candidates": [{"side": "e3", "a": f["a"], "b": f["b"],
                                         "fmt": "wkt"}]})
    need, prow = set(), []
    for run, lane, r in load_pairs_rows():
        if r["crash"] not in ("0", "", "False") or r["b_verdict"] == "B":
            need.add(r["key"])
            prow.append((run, lane, r))
    hx = load_eval_hex(need)
    for run, lane, r in prow:
        a, b = hx[r["key"]]
        src = {"corpus": "sweep", "run": run, "seed": r["seed"], "table": r["table"],
               "id_a": r["id_a"], "id_b": r["id_b"], "key": r["key"],
               "a_verdict": r["a_verdict"], "b_verdict": r["b_verdict"],
               "crash_functions": r["crash_functions"]}
        cand = [{"side": r["table"], "a": a, "b": b, "fmt": "hex"}]
        rid = f"{run}:{r['seed']}:{r['table']}:{r['id_a']}-{r['id_b']}"
        if r["crash"] not in ("0", "", "False"):
            rows.append({"set": "Crash1594", "row": rid, "source": src, "candidates": cand})
        if r["b_verdict"] == "B":
            rows.append({"set": "B", "row": rid, "source": src, "candidates": cand})
    # final.csv: O1, O2, N2 sweep pairs
    dumps = Dumps()
    fmap = {"O1-line": "O1", "O1-poly": "O1", "O2": "O2", "N2": "N2"}
    with open(D / "classify-2026-11-07/extra-hits/final.csv", newline="",
              encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            s = fmap.get(r["final"])
            if not s:
                continue
            ga = dumps.rows(r["run"], r["seed"], r["table"], r["id_a"])
            gb = dumps.rows(r["run"], r["seed"], r["table"], r["id_b"])
            cand = [{"side": r["table"], "a": ha, "b": hb, "fmt": "hex"}
                    for va, ha in ga for vb, hb in gb]
            rows.append({"set": s, "row": f"{r['run']}:{r['seed']}:{r['table']}:"
                                          f"{r['id_a']}-{r['id_b']}",
                         "source": {"corpus": "sweep-final", "run": r["run"],
                                    "seed": r["seed"], "table": r["table"],
                                    "id_a": r["id_a"], "id_b": r["id_b"], "final": r["final"],
                                    "group": r["group"], "note": r["note"], "tag": r["tag"],
                                    "n_rows": [len(ga), len(gb)]},
                         "candidates": cand})
    # evidence rows: V1 (run2), N2 (run1), N1 (both)
    cls = {}
    with open(D / "classify-2026-11-07/classes-lead-2026-11-07.csv", newline="",
              encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            cls[(r["run"], r["case_id"])] = r["class"]
    gh = geoms_hex()
    want = {"V1": ("run2",), "N2": ("run1",), "N1": ("run1", "run2")}
    for run in ("run1", "run2"):
        with open(D / "classify-2026-11-07" / run / "evidence-joined.csv", newline="",
                  encoding="utf-8") as fh:
            for i, r in enumerate(csv.DictReader(fh)):
                c = cls.get((run, r["case_id"]), "")
                s = c.split(" ")[0]
                if s not in want or run not in want[s]:
                    continue
                cand = []
                for side in ("t0", "t1"):
                    ga = gh.get((run, r["seed"], side, r["a1_id"]), [])
                    gb = gh.get((run, r["seed"], side, r["a2_id"]), [])
                    cand += [{"side": side, "a": ha, "b": hb, "fmt": "hex"}
                             for ha in ga for hb in gb]
                rows.append({"set": s, "row": f"{run}:{r['case_id']}:{r['record']}:"
                                              f"{r['pair_index']}:{i}",
                             "source": {"corpus": "spatter-q2", "run": run,
                                        "case_id": r["case_id"], "seed": r["seed"],
                                        "record": r["record"], "pair_index": r["pair_index"],
                                        "a1_id": r["a1_id"], "a2_id": r["a2_id"],
                                        "predicate": r["predicate"], "oracle": r["oracle"],
                                        "d": r["d"], "class": c},
                             "candidates": cand})
    for r in rows:
        ks = sorted({k for k in (cand_key(c) for c in r["candidates"]) if k})
        r["key"] = "|".join(ks) if ks else None
        for c in r["candidates"]:
            c["key"] = cand_key(c)
    return rows


# --- negatives --------------------------------------------------------------------------------

E3_PREFILTER = {
    "A": lambda a, b: "EMPTY" in a or "EMPTY" in b,
    "B": lambda a, b: "EMPTY" in a or "EMPTY" in b,
    "V1": lambda a, b: "EMPTY" in a or "EMPTY" in b,
    "Crash1594": lambda a, b: "EMPTY" in a or "EMPTY" in b,
    "O1": lambda a, b: True,
    "O2": lambda a, b: "LINESTRING" in a + b and "POINT" in a + b,
    "N2": lambda a, b: "GEOMETRYCOLLECTION (GEOMETRYCOLLECTION" in a + b
                       or "GEOMETRYCOLLECTION (MULTI" in a + b,
    "N1": lambda a, b: "LINESTRING" in a + b,
}


def e3_pool(pools: dict, stats: Counter) -> None:
    for lane in range(5):
        uri = (X / "runs/e3" / f"lane{lane}.sqlite").as_uri() + "?mode=ro&immutable=1"
        c = sqlite3.connect(uri, uri=True)
        flagged = {r[0] for r in c.execute("SELECT DISTINCT pair_id FROM violations")}
        q = ("SELECT p.pair_id, p.a, p.b, cp.seed, cp.kind, cp.idx, cp.arm FROM pairs p "
             "JOIN campaign_pairs cp ON cp.pair_id = p.pair_id "
             "WHERE cp.crash_events = 0 AND cp.harness_exception = 0")
        for pid, a, b, seed, kind, idx, arm in c.execute(q):
            stats["e3_campaign_pairs_no_crash"] += 1
            if pid in flagged:
                stats["e3_flagged"] += 1
                continue
            stats["e3_unflagged"] += 1
            pre = [r for r in RULES if E3_PREFILTER[r](a, b)]
            if not pre:
                continue
            try:
                ga, gb = shapely.from_wkt(a), shapely.from_wkt(b)
                fm = forms.forms(ga, gb)
            except Exception:  # noqa: BLE001
                stats["e3_parse_error"] += 1
                continue
            hits = [r for r in pre if fm[r]]
            if not hits:
                continue
            k = forms.norm_key(ga, gb)
            item = {"source": {"corpus": "E3", "lane": lane, "pair_id": pid, "seed": seed,
                               "kind": kind, "idx": idx, "arm": arm},
                    "candidates": [{"side": "e3", "a": a, "b": b, "fmt": "wkt", "key": k}],
                    "key": k}
            for r in hits:
                pools[r].setdefault(k, item)
        c.close()
        print(f"e3 lane{lane}: pools {[len(pools[r]) for r in RULES]}", flush=True)


def sweep_pool(pools: dict, stats: Counter) -> None:
    keep = {}
    for run, lane, r in load_pairs_rows():
        stats["sweep_rows"] += 1
        if (r["n_violations"] != "0" or r["crash"] not in ("0", "", "False") or r["error"]
                or r["b_verdict"] not in ("n/a", "not-B")):
            stats["sweep_rows_flagged_or_error"] += 1
            continue
        stats["sweep_rows_unflagged"] += 1
        keep.setdefault(r["key"], (run, lane, r))
    hx = load_eval_hex(set(keep))
    for key, (run, lane, r) in keep.items():
        a, b = hx[key]
        try:
            ga, gb = forms.parse(a, "hex"), forms.parse(b, "hex")
            fm = forms.forms(ga, gb)
        except Exception:  # noqa: BLE001
            stats["sweep_parse_error"] += 1
            continue
        hits = [x for x in RULES if fm[x]]
        if not hits:
            continue
        k = forms.norm_key(ga, gb)
        item = {"source": {"corpus": "sweep", "run": run, "seed": r["seed"],
                           "table": r["table"], "id_a": r["id_a"], "id_b": r["id_b"],
                           "key": key},
                "candidates": [{"side": r["table"], "a": a, "b": b, "fmt": "hex", "key": k}],
                "key": k}
        for x in hits:
            pools[x].setdefault(k, item)
    print(f"sweep: pools {[len(pools[r]) for r in RULES]}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--skip-e3", action="store_true")
    a = ap.parse_args()
    out = Path(a.out) / "inputs"
    out.mkdir(parents=True, exist_ok=True)
    known = known_sets()
    jl(out / "known.jsonl", known)
    summary = {"known": {}, "negatives": {}, "form_definitions": forms.FORM_DEFINITIONS,
               "seed": SEED}
    for s in RULES:
        rs = [r for r in known if r["set"] == s]
        summary["known"][s] = {"rows": len(rs), "distinct": len({r["key"] for r in rs}),
                               "rows_without_candidate": sum(1 for r in rs
                                                             if not r["candidates"]),
                               "by_source": dict(Counter(r["source"]["corpus"] for r in rs))}
    print(json.dumps(summary["known"], indent=1), flush=True)
    known_keys = set()
    for r in known:
        for c in r["candidates"]:
            if c.get("key"):
                known_keys.add(c["key"])
    pools, stats = {r: {} for r in RULES}, Counter()
    sweep_pool(pools, stats)
    if not a.skip_e3:
        e3_pool(pools, stats)
    negs = []
    for rule in RULES:
        pool = [pools[rule][k] for k in sorted(pools[rule]) if k not in known_keys]
        excluded = len(pools[rule]) - len(pool)
        rng = random.Random(SEED)
        draw = rng.sample(pool, min(N_NEG, len(pool)))
        for i, it in enumerate(draw):
            negs.append({"set": f"neg:{rule}", "rule": rule, "row": f"neg:{rule}:{i}",
                         **it})
        summary["negatives"][rule] = {
            "pool_distinct": len(pool), "excluded_as_known_positive": excluded,
            "pool_by_corpus": dict(Counter(x["source"]["corpus"] for x in pool)),
            "drawn": len(draw),
            "drawn_by_corpus": dict(Counter(x["source"]["corpus"] for x in draw))}
    summary["pool_stats"] = dict(stats)
    jl(out / "negatives.jsonl", negs)
    (out / "sets-summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("negatives", "pool_stats")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

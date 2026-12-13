"""Q1 "Sees" pipeline: whether the oracles flag the inputs of each defect class (the four oracles,
when a flag sees a class, measures; repairs of the defect ledger).

Host commands (Python of X/.venv; no database):
  draw      --reach R --out O [--M n]  pools per class x corpus (single-rule / multi-rule),
                                       exclusions, the seeded draw (multi-rule only with --M);
                                       writes O/draw/{pools.csv, exclusions.csv, drawn.jsonl,
                                       draw.json}
  plan      --out O [--chunk k] [--only FILE]
                                       unique inputs of the draw, ordered (classes without crashes
                                       first, A and Crash1594 last), cut into chunks
                                       O/chunks/cNNNN/src.jsonl; --only keeps the input_keys listed
  measures  --out O                    O/measures/*.csv and summary.json from O/attribution/
Container commands (scc-match-runner, sharing the netns of this lane's pinned server):
  prepare   --out /out --chunk C       hex EWKB, exact WKT, repaired inputs (ledger functions on the
                                       pinned image); C/inputs.jsonl (swap format, seed_id) and
                                       C/meta.jsonl
  oracle1   --out /out --chunk C       X's eval_pair (tavs.triage, index join on) per input of
                                       C/inputs.jsonl; C/o1.jsonl (resumable)
  attribute --out /out                 attribution for every drawn item from all chunks; O1/O2 side
                                       rules and the N1 cos(pi/64) check on pinned;
                                       O/attribution/{items.jsonl, flags.jsonl, n1_cos.jsonl}
A file STOP in O stops prepare/oracle1/attribute between inputs (exit 3).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import random
import re
import sys
import time
import traceback
from collections import Counter, defaultdict
from pathlib import Path

sys.dont_write_bytecode = True
IN_CONTAINER = Path("/ledger/scc_ledger").exists()
LEDGER = "/ledger" if IN_CONTAINER else \
    str(Path(__file__).resolve().parents[1] / "ledger")
XDIR = "/x" if IN_CONTAINER else \
    os.environ.get("SCC_X_DIR", "x")
for p_ in (LEDGER, XDIR):
    if p_ not in sys.path:
        sys.path.insert(0, p_)

RULES = ["A", "Crash1594", "B", "V1", "O1", "O2", "N2", "N1"]
REPAIR = {"A": "empty", "Crash1594": "empty", "B": "empty", "V1": "empty", "N2": "flat",
          "N1": "split", "O1": None, "O2": None}
REPAIR_SQL = {"empty": "scc_remove_empty", "flat": "scc_flatten_nested",
              "split": "scc_split_closed_nonsimple"}
CRASH_CLASSES = ("A", "Crash1594")
CLASS_ORDER = ["B", "V1", "O1", "O2", "N2", "N1", "A", "Crash1594"]
CORPORA = ("e3", "spatter")
SEED = 20261109
N_SINGLE = 50
COORD_LIMIT = 2 ** 20
COORD_MAPS = ("FlipCoordinates", "Affine2D", "Affine3D")
CONTEXTS = ("copies", "fillers")


def jdump(o) -> str:
    return json.dumps(o, default=str, ensure_ascii=False, separators=(",", ":"))


def read_jsonl(p):
    p = Path(p)
    if not p.exists():
        return
    with p.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    pass          # a line cut by an interrupted write


def open_append(p: Path):
    if p.exists() and p.stat().st_size:
        with p.open("rb") as fh:
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                with p.open("ab") as fa:
                    fa.write(b"\n")
    return p.open("a", encoding="utf-8")


def write_csv(path: Path, rows: list[dict], fields: list[str] | None = None):
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = fields or (list(rows[0]) if rows else ["empty"])
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def combine(vs):
    if "holds" in vs:
        return "holds"
    if "rule-error" in vs:
        return "rule-error"
    return "does-not-hold"


def exec_id(input_key: str) -> str:
    return "i-" + hashlib.sha256(input_key.encode()).hexdigest()[:16]


def sha256_file(p) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def stopped(out: Path) -> bool:
    return (out / "STOP").exists()


# =============================================================================================
# draw (host)
# =============================================================================================

def coord_ok(text: str, fmt: str) -> tuple[bool, str]:
    import numpy as np
    import shapely
    try:
        g = shapely.from_wkb(bytes.fromhex(text)) if fmt == "hex" else shapely.from_wkt(text)
    except Exception as exc:  # noqa: BLE001
        return False, f"unparsable: {type(exc).__name__}"
    c = shapely.get_coordinates(g, include_z=bool(shapely.has_z(g)))
    if not len(c):
        return True, "no coordinates"
    if not np.isfinite(c).all():
        return False, "non-finite coordinate"
    if not (c == np.round(c)).all():
        return False, "non-integer coordinate"
    if (np.abs(c) >= COORD_LIMIT).any():
        return False, "|coordinate| >= 2^20"
    return True, "ok"


def load_reach(reach: Path):
    """input_key -> {norm_key, verdicts (merged over records), corpora: {corpus: {sides}},
    results (per class, first record holding it)}; texts from the queues."""
    import sqlite3
    from urllib.parse import quote
    inp = {}
    for r in read_jsonl(reach / "per_input.jsonl"):
        ik = r["input_key"]
        x = inp.setdefault(ik, {"input_key": ik, "norm_key": r["norm_key"], "verdicts": {},
                                "rows": {}, "results": {}, "parts": []})
        x["parts"].append(r["record_part"])
        for k, v in (r.get("verdicts_all_records") or r["verdicts"]).items():
            x["verdicts"][k] = combine([x["verdicts"][k], v]) if k in x["verdicts"] else v
        x["rows"].update(r.get("rows") or {})
        for k, v in r["results"].items():
            # keep the result of a record where the class holds (its evidence is used later)
            if k not in x["results"] or r["verdicts"].get(k) == "holds":
                x["results"][k] = v
    for x in inp.values():
        cs = defaultdict(set)
        for key in x["rows"]:
            corpus, grp, kind, side, wrap = key.split("|")
            if corpus in CORPORA:
                cs[corpus].add(side)
        x["corpora"] = {c: sorted(s) for c, s in cs.items()}
    texts = {}
    for part in ("e3", "spatter"):
        qp = reach / f"queue-{part}.sqlite"
        if not qp.exists():
            continue
        q = sqlite3.connect("file:" + quote(str(qp).replace("\\", "/")) + "?mode=ro&immutable=1",
                            uri=True)
        for ik, at, bt, fmt in q.execute("SELECT input_key, a_text, b_text, fmt FROM inputs "
                                         "WHERE a_text IS NOT NULL"):
            if ik in inp and ik not in texts:
                texts[ik] = (at, bt, fmt)
        q.close()
    return inp, texts


def cmd_draw(a) -> int:
    reach, out = Path(a.reach), Path(a.out)
    dd = out / "draw"
    dd.mkdir(parents=True, exist_ok=True)
    inp, texts = load_reach(reach)
    # per input: single / multi per holding class, exclusion
    pools = defaultdict(lambda: defaultdict(list))      # (class, corpus, pool) -> nk -> [ik]
    excl = defaultdict(Counter)                          # (class, corpus, pool) -> reasons
    excl_nk = defaultdict(set)
    combo_of = {}
    for ik, x in inp.items():
        v = x["verdicts"]
        held = [c for c in RULES if v.get(c) == "holds"]
        if not held or not x["corpora"]:
            continue
        if ik in texts:
            at, bt, fmt = texts[ik]
            oka, ra = coord_ok(at, fmt)
            okb, rb = coord_ok(bt, fmt)
            ok, why = oka and okb, (ra if not oka else rb)
        else:
            ok, why = False, "no texts in the reach queues"
        for c in held:
            others = {k: s for k, s in v.items() if k != c}
            # single-rule = no other rule holds; another rule in rule error is
            # kept in the combo label (on these inputs the errors come from the crash or a missing
            # primer, not from evidence of a second class), not moved to multi-rule
            single = all(s != "holds" for s in others.values())
            pool = "single" if single else "multi"
            combo = "+".join(sorted([c] + [k for k, s in others.items() if s == "holds"],
                                    key=RULES.index)) + "".join(
                f"+{k}:rule-error" for k in RULES if others.get(k) == "rule-error")
            combo_of[(ik, c)] = combo
            for corpus in x["corpora"]:
                key = (c, corpus, pool)
                if ok:
                    pools[key][x["norm_key"]].append(ik)
                else:
                    excl[key][why] += 1
                    excl_nk[key].add(x["norm_key"])
    drawn, table, extab = [], [], []
    for c in RULES:
        for corpus in CORPORA:
            sn = pools[(c, corpus, "single")]
            for pool in ("single", "multi"):
                key = (c, corpus, pool)
                p = pools[key]
                nks = sorted(p)
                if pool == "multi":
                    # a norm_key with a single-rule input is in the single-rule pool only
                    nks = [k for k in nks if k not in sn]
                cap = N_SINGLE if pool == "single" else (a.M if a.M is not None else 0)
                rng = random.Random(f"{SEED}:{c}:{corpus}:{pool}")
                order = list(nks)
                rng.shuffle(order)
                pick = order[:cap]
                for rank, nk in enumerate(pick):
                    cands = sorted(set(p[nk]))
                    ik = random.Random(f"{SEED}:{c}:{corpus}:{pool}:{nk}").choice(cands)
                    x = inp[ik]
                    at, bt, fmt = texts[ik]
                    drawn.append({
                        "item": f"{c}|{corpus}|{pool}|{rank:03d}", "class": c, "corpus": corpus,
                        "pool": pool, "rank": rank, "norm_key": nk, "input_key": ik,
                        "input_id": exec_id(ik), "combo": combo_of[(ik, c)],
                        "sides": x["corpora"][corpus], "n_candidates": len(cands),
                        "verdicts": x["verdicts"], "a_text": at, "b_text": bt, "fmt": fmt,
                        "rule_result": x["results"].get(c)})
                combos = Counter(combo_of[(ik, c)] for nk in nks for ik in set(p[nk]))
                table.append({"class": c, "corpus": corpus, "pool": pool,
                              "norm_keys": len(nks),
                              "inputs": sum(len(set(p[k])) for k in nks),
                              "cap": cap if (pool == "single" or a.M is not None) else "M unset",
                              "drawn": len(pick),
                              "excluded_inputs": sum(excl[key].values()),
                              "excluded_norm_keys_without_eligible_input": len(
                                  {k for k in excl_nk[key] if k not in p}),
                              "multi_rule_combinations": jdump(dict(combos)) if combos else ""})
                for why, n in sorted(excl[key].items()):
                    extab.append({"class": c, "corpus": corpus, "pool": pool, "reason": why,
                                  "inputs": n})
    write_csv(dd / "pools.csv", table)
    write_csv(dd / "exclusions.csv", extab, ["class", "corpus", "pool", "reason", "inputs"])
    with (dd / "drawn.jsonl").open("w", encoding="utf-8") as fh:
        for d in drawn:
            fh.write(jdump(d) + "\n")
    prov = {"reach": str(reach), "per_input_sha256": sha256_file(reach / "per_input.jsonl"),
            "M": a.M, "seed": SEED, "n_single": N_SINGLE, "inputs_read": len(inp),
            "drawn": len(drawn), "unique_inputs": len({d["input_key"] for d in drawn}),
            "code_sha256": sha256_file(__file__),
            "when": time.strftime("%Y-%m-%dT%H:%M:%S")}
    (dd / "draw.json").write_text(json.dumps(prov, indent=1), encoding="utf-8")
    print("draw", jdump({k: prov[k] for k in ("M", "inputs_read", "drawn", "unique_inputs")}))
    for t in table:
        print(f"  {t['class']:9} {t['corpus']:7} {t['pool']:6} norm_keys={t['norm_keys']:6} "
              f"drawn={t['drawn']:3} excluded_inputs={t['excluded_inputs']}")
    return 0


# =============================================================================================
# plan (host)
# =============================================================================================

def cmd_plan(a) -> int:
    out = Path(a.out)
    drawn = list(read_jsonl(out / "draw" / "drawn.jsonl"))
    if a.only:
        keep = {line.strip() for line in Path(a.only).read_text(encoding="utf-8").splitlines()
                if line.strip()}
        drawn = [d for d in drawn if d["input_key"] in keep]
    by = {}
    for d in drawn:
        e = by.setdefault(d["input_id"], {"input_id": d["input_id"], "input_key": d["input_key"],
                                          "a_text": d["a_text"], "b_text": d["b_text"],
                                          "fmt": d["fmt"], "classes": set(), "repairs": set()})
        e["classes"].add(d["class"])
        if REPAIR[d["class"]]:
            e["repairs"].add(REPAIR[d["class"]])
    done = set()
    cdir = out / "chunks"
    if cdir.exists():   # inputs already planned keep their chunk (resumable, M may grow)
        for f in cdir.glob("c*/src.jsonl"):
            done |= {r["input_id"] for r in read_jsonl(f)}
    todo = [e for e in by.values() if e["input_id"] not in done]

    def order(e):
        crash = any(c in CRASH_CLASSES for c in e["classes"])
        return (crash, min(CLASS_ORDER.index(c) for c in e["classes"]), e["input_id"])
    todo.sort(key=order)
    n0 = len(list(cdir.glob("c*"))) if cdir.exists() else 0
    k = a.chunk
    for i in range(0, len(todo), k):
        d = cdir / f"c{n0 + i // k:04d}"
        d.mkdir(parents=True, exist_ok=True)
        with (d / "src.jsonl").open("w", encoding="utf-8") as fh:
            for e in todo[i:i + k]:
                fh.write(jdump(dict(e, classes=sorted(e["classes"], key=RULES.index),
                                    repairs=sorted(e["repairs"]))) + "\n")
    print(f"plan: {len(by)} unique inputs, {len(done)} already in chunks, {len(todo)} new in "
          f"{math.ceil(len(todo) / k) if todo else 0} chunks of up to {k}")
    return 0


# =============================================================================================
# container side: database helpers
# =============================================================================================

def ledger_db():
    from scc_ledger import db
    return db


def exact_wkt(conn, hexewkb: str):
    """As scc_match.r3.wkt_from_ewkb: a WKT that gives back the same bytes in PostGIS and parses
    in Shapely (X's Pair is WKT)."""
    import shapely
    g = shapely.from_wkb(bytes.fromhex(hexewkb))
    cands = [("shapely", shapely.to_wkt(g, rounding_precision=-1, trim=True))]
    cands.append(("postgis20", conn.execute("SELECT ST_AsText(%s::geometry, 20)",
                                            (hexewkb,)).fetchone()[0]))
    for how, w in cands:
        same = conn.execute("SELECT ST_AsBinary(ST_GeomFromText(%s)) = ST_AsBinary(%s::geometry)",
                            (w, hexewkb)).fetchone()[0]
        if not same:
            continue
        try:
            shapely.from_wkt(w)
        except Exception:  # noqa: BLE001
            continue
        return w, how
    return None, "no WKT gives back the stored bytes"


def cmd_prepare(a) -> int:
    db = ledger_db()
    out = Path(a.out)
    c = out / a.chunk
    if (c / "inputs.jsonl").exists() and (c / "meta.jsonl").exists():
        print(f"prepare {a.chunk}: already done")
        return 0
    vers = db.setup("pinned")
    lines, meta = [], []
    with db.connect("pinned") as conn:
        for e in read_jsonl(c / "src.jsonl"):
            iid = e["input_id"]
            if e["fmt"] == "hex":
                ha, hb = e["a_text"], e["b_text"]
            else:
                ha, hb = conn.execute("SELECT ST_AsHEXEWKB(%s::geometry), ST_AsHEXEWKB(%s::geometry)",
                                      (e["a_text"], e["b_text"])).fetchone()
            wa, howa = exact_wkt(conn, ha)
            wb, howb = exact_wkt(conn, hb)
            lines.append({"input_id": iid, "a": ha, "b": hb})
            meta.append({"input_id": iid, "role": "original", "input_key": e["input_key"],
                         "classes": e["classes"], "a": ha, "b": hb, "wkt_a": wa, "wkt_b": wb,
                         "wkt_from": [howa, howb]})
            for rp in e["repairs"]:
                f = REPAIR_SQL[rp]
                try:
                    ra, rb, ca, cb = conn.execute(
                        f"SELECT ST_AsHEXEWKB({f}(%(a)s::geometry)), ST_AsHEXEWKB({f}(%(b)s::geometry)), "
                        f"ST_AsEWKB({f}(%(a)s::geometry)) <> ST_AsEWKB(%(a)s::geometry), "
                        f"ST_AsEWKB({f}(%(b)s::geometry)) <> ST_AsEWKB(%(b)s::geometry)",
                        {"a": ha, "b": hb}).fetchone()
                except Exception as exc:  # noqa: BLE001
                    meta.append({"input_id": f"{iid}-r{rp}", "role": "repaired", "repair": rp,
                                 "of": iid, "error": f"{type(exc).__name__}: {str(exc)[:300]}"})
                    continue
                rwa, rhowa = exact_wkt(conn, ra)
                rwb, rhowb = exact_wkt(conn, rb)
                rid = f"{iid}-r{rp}"
                lines.append({"input_id": rid, "a": ra, "b": rb, "seed_id": iid})
                meta.append({"input_id": rid, "role": "repaired", "repair": rp, "of": iid,
                             "a": ra, "b": rb, "changed": [bool(ca), bool(cb)],
                             "wkt_a": rwa, "wkt_b": rwb, "wkt_from": [rhowa, rhowb]})
    for name, rows in (("meta.jsonl", meta), ("inputs.jsonl", lines)):
        tmp = c / (name + ".tmp")
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            for r in rows:
                fh.write(jdump(r) + "\n")
        os.replace(tmp, c / name)
    (c / "prepare.json").write_text(json.dumps({"server": vers}, indent=1), encoding="utf-8")
    print(f"prepare {a.chunk}: {len(lines)} swap inputs, {len(meta)} meta records")
    return 0


# =============================================================================================
# oracle 1 (container): X unchanged
# =============================================================================================

def o1_flags(rec: dict) -> list[dict]:
    """Flags of one oracle-1 record: counted violations except R11, and one flag per crashed
    function. Identity as X records it: (rule, sub, function, orientation)."""
    fl = []
    for v in rec.get("violations") or []:
        if v["rule"] == "R11" or not v.get("counted"):
            continue
        fl.append({"id": f"{v['rule']}|{v['sub']}|{v['function']}|{v['orientation']}",
                   "rule": v["rule"], "sub": v["sub"], "function": v["function"],
                   "orientation": v["orientation"]})
    for fn in (rec.get("crash") or {}).get("functions", []):
        fl.append({"id": f"crash|{fn}", "rule": "crash", "sub": None, "function": fn,
                   "orientation": None})
    return fl


def cmd_oracle1(a) -> int:
    from tavs.analysis import counted
    from tavs.db import Target
    from tavs.pair import Pair
    from tavs.rules import crash_list
    from tavs.triage import _vdict, eval_pair
    out = Path(a.out)
    c = out / a.chunk
    dest = c / "o1.jsonl"
    done = {r["input_id"] for r in read_jsonl(dest)}
    meta = [m for m in read_jsonl(c / "meta.jsonl") if "error" not in m]
    db = ledger_db()
    db.wait_ready("pinned")
    with db.connect("pinned", "postgres") as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS postgis")
    target = Target("pinned", port=5432)
    with open_append(dest) as fh:
        for m in meta:
            if m["input_id"] in done:
                continue
            if stopped(out):
                print("STOP file found")
                return 3
            t0 = time.perf_counter()
            rec = {"input_id": m["input_id"], "role": m["role"]}
            if m.get("wkt_a") is None or m.get("wkt_b") is None:
                rec["error"] = "no exact WKT"
            else:
                try:
                    pair = Pair(a=m["wkt_a"], b=m["wkt_b"], coord="int", kind="overlay",
                                source="scc-sees")
                    ev = eval_pair(target, pair, True)
                    outs = [o for o in ev.outcomes if o.kind == "crash"]
                    fns = set(crash_list(ev))
                    for o in outs:
                        mm = re.fullmatch(r"batch:(\w+):(ab|ba)", o.stage)
                        if mm:
                            fns.add(f"ST_{mm.group(1)}")
                    rec.update(
                        violations=[dict(_vdict(v), counted=counted(_vdict(v)))
                                    for v in ev.violations],
                        crash={"crash": bool(outs) or bool(fns), "functions": sorted(fns),
                               "stages": [o.stage for o in outs]},
                        rules_run=ev.rules_run, tiers=ev.info.get("tiers"),
                        outcomes=dict(Counter(o.kind for o in ev.outcomes)))
                except Exception as exc:  # noqa: BLE001
                    rec["error"] = f"{type(exc).__name__}: {exc}"[:800]
                    rec["traceback"] = traceback.format_exc()[-1500:]
                finally:
                    target.close()
            rec["seconds"] = round(time.perf_counter() - t0, 3)
            fh.write(jdump(rec) + "\n")
            fh.flush()
            print(f"o1 {m['input_id']}: {rec['seconds']} s, "
                  f"{len(o1_flags(rec)) if 'error' not in rec else rec['error'][:80]}", flush=True)
    return 0


# =============================================================================================
# attribution (container)
# =============================================================================================

def last_by(records, key):
    """Records of a resumed swap run can repeat (an input cut before its inputs-done line);
    the last record per key wins."""
    d = {}
    for r in records:
        d[key(r)] = r
    return d


def q_key(r):
    return (r["input_id"], r["oracle"], r["transformation"], r["draw"], r["predicate"],
            r["number"])


def m_key(r):
    return (r["input_id"], r["transformation"], r["draw"])


def b_key(r):
    return (r["input_id"], r["oracle"], r["transformation"], r["draw"])


SWAP_DIR = "/swap" if IN_CONTAINER else \
    os.environ.get("SCC_SWAP_DIR", "swap")


def own_set(context, a, b):
    """The harness's own-pair definition (swap/own_pairs.py, frozen)."""
    if SWAP_DIR not in sys.path:
        sys.path.insert(0, SWAP_DIR)
    from own_pairs import own_pairs
    return own_pairs(context, a, b)


def flagged_pairs_q(r, own):
    """(own pairs, non-own pairs) flagged in a query record: disagreeing pairs and crash pairs."""
    ps = [(d[0], d[1], d[2]) for d in r.get("disagree", [])]
    ps += [(p[0], p[1], f"crash-{s}") for s in ("t0", "t1") for p in r.get(f"crash_pairs_{s}", [])]
    return ([p for p in ps if (p[0], p[1]) in own], [p for p in ps if (p[0], p[1]) not in own])


def flagged_pairs_m(r, own):
    ps = [(d[0], d[1], "matrix-differs") for d in r["matrix_differs"]]
    ps += [(d[0], d[1], "matrix-crash") for d in r["matrix_crash"]]
    return ([p for p in ps if (p[0], p[1]) in own], [p for p in ps if (p[0], p[1]) not in own])


class SideRules:
    """O1/O2 rule on the t0 side (as compared: affine t0 statements re-applied on pinned) and the
    t1 side (t1_rows) of one flagged own pair; cached per geometry pair."""

    def __init__(self, db):
        from scc_ledger import rules
        self.rules, self.db = rules, db
        self.cache, self.t0cache = {}, {}

    def t0_as_compared(self, hexewkb, stmts):
        key = (hexewkb, tuple(stmts))
        if key in self.t0cache:
            return self.t0cache[key]
        g = hexewkb
        with self.db.connect("pinned") as conn:
            for s in stmts:
                m = re.fullmatch(r"\s*UPDATE t0 SET geom = (.*?)\s*", s)
                if not m:
                    raise ValueError(f"unexpected t0 statement {s!r}")
                g = conn.execute(f"SELECT ST_AsHEXEWKB({m.group(1)}) FROM (SELECT %s::geometry AS geom) s",
                                 (g,)).fetchone()[0]
        self.t0cache[key] = g
        return g

    def verdict(self, cls, x, y):
        key = (cls, x, y)
        if key not in self.cache:
            vs = [self.rules.run_rule(cls, p, q, "hex")["verdict"] for p, q in ((x, y), (y, x))]
            self.cache[key] = combine(vs)
        return self.cache[key]


def o1_named(flag, cls, rule_result):
    """O1/O2, oracle 1: an R1 or R2 failure on the call the class's rule names (the matrix
    ST_Relate: R2 'Relate transpose'; R1 '<P> vs matrix' in a named orientation)."""
    if flag["rule"] == "R2":
        return flag["sub"] == "Relate transpose"
    if flag["rule"] != "R1":
        return False
    if cls == "O1":
        return True        # O1 names both matrices, M(a,b) and M(b,a)
    held = [o for o, r in ((rule_result or {}).get("orders") or {}).items()
            if r.get("verdict") == "holds"]
    return flag["orientation"] in held


def cmd_attribute(a) -> int:
    db = ledger_db()
    out = Path(a.out)
    ad = out / "attribution"
    ad.mkdir(exist_ok=True)
    db.setup("pinned")
    side = SideRules(db)
    drawn = list(read_jsonl(out / "draw" / "drawn.jsonl"))
    meta, o1 = {}, {}
    swap = {ctx: {"q": [], "m": [], "b": [], "d": [], "pred": None} for ctx in CONTEXTS}
    for ch in sorted((out / "chunks").glob("c*")):
        for m in read_jsonl(ch / "meta.jsonl"):
            meta[m["input_id"]] = m
        for r in read_jsonl(ch / "o1.jsonl"):
            o1[r["input_id"]] = r
        for ctx in CONTEXTS:
            sd = ch / f"swap-{ctx}"
            for k, f in (("q", "queries.jsonl"), ("m", "matrices.jsonl"), ("b", "builds.jsonl"),
                         ("d", "inputs-done.jsonl")):
                swap[ctx][k] += list(read_jsonl(sd / f))
            if swap[ctx]["pred"] is None and (sd / "run.json").exists():
                rj = json.loads((sd / "run.json").read_text(encoding="utf-8"))
                swap[ctx]["pred"] = rj.get("predicates")
                swap[ctx]["reuse_t0"] = rj.get("reuse_t0")
    S = {}
    for ctx in CONTEXTS:
        s = swap[ctx]
        S[ctx] = {"done": {d["input_id"]: d for d in s["d"]},
                  "q": last_by(s["q"], q_key), "m": last_by(s["m"], m_key),
                  "b": last_by(s["b"], b_key)}
        byin = defaultdict(list)
        for r in S[ctx]["q"].values():
            byin[r["input_id"]].append(r)
        S[ctx]["q_in"] = byin
        byin = defaultdict(list)
        for r in S[ctx]["m"].values():
            byin[r["input_id"]].append(r)
        S[ctx]["m_in"] = byin
        byin = defaultdict(list)
        for r in S[ctx]["b"].values():
            byin[r["input_id"]].append(r)
        S[ctx]["b_in"] = byin
    items_f = (ad / "items.jsonl").open("w", encoding="utf-8")
    flags_f = (ad / "flags.jsonl").open("w", encoding="utf-8")
    n1_f = (ad / "n1_cos.jsonl").open("w", encoding="utf-8")
    mismatch = 0
    for d in drawn:
        if stopped(out):
            print("STOP file found")
            return 3
        iid, cls = d["input_id"], d["class"]
        rp = REPAIR[cls]
        rid = f"{iid}-r{rp}" if rp else None
        m0 = meta.get(iid)
        item = {k: d[k] for k in ("item", "class", "corpus", "pool", "rank", "input_key",
                                  "input_id", "combo", "sides")}
        item["repair"] = rp
        item["repaired_id"] = rid
        if m0 is None:
            item["status"] = "not prepared"
            items_f.write(jdump(item) + "\n")
            continue
        if rid:
            rm = meta.get(rid) or {}
            item["repair_changed"] = rm.get("changed")
            item["repair_error"] = rm.get("error")
        res = {}
        # ---- oracle 1
        r0 = o1.get(iid)
        if r0 is None or "error" in r0:
            res["o1"] = {"tried": False, "why": "no record" if r0 is None else r0["error"][:200]}
        else:
            fl = o1_flags(r0)
            rr = o1.get(rid) if rid else None
            att, un = [], []
            if rp and (rr is None or "error" in rr):
                res["o1"] = {"tried": False, "why": "repaired input without oracle-1 record"}
            else:
                rep_ids = {f["id"] for f in o1_flags(rr)} if rp else set()
                for f in fl:
                    ok = (f["id"] not in rep_ids) if rp else o1_named(f, cls, d["rule_result"])
                    (att if ok else un).append(f)
                    flags_f.write(jdump({"item": d["item"], "class": cls, "oracle": 1,
                                         "context": None, "flag": f["id"],
                                         "attributed": ok}) + "\n")
                res["o1"] = {"tried": True, "seen": bool(att), "attributed": [f["id"] for f in att],
                             "unattributed_own": len(un), "unattributed_nonown": 0,
                             "unattributed_ids": [f["id"] for f in un],
                             "seconds": r0["seconds"],
                             "seconds_repaired": rr["seconds"] if rr else None}
        # ---- oracles 2 to 4, per context
        for ctx in CONTEXTS:
            T = S[ctx]
            if iid not in T["done"] or (rid and rid not in T["done"]):
                for orc in (2, 3, 4):
                    res[f"o{orc}:{ctx}"] = {"tried": False, "why": "swap run not done"}
                continue
            dn = T["done"][iid]
            own = own_set(ctx, m0["a"], m0["b"])
            t0rows = {r[0]: r[1] for r in (dn.get("t0_rows") or [])}
            idx_types = dn["index_types"]
            builds = {(r["oracle"], r["transformation"], r["draw"]): r for r in T["b_in"][iid]}
            rq = {(r["oracle"], r["transformation"], r["draw"], r["predicate"], r["number"]): r
                  for r in T["q_in"].get(rid, [])} if rid else {}
            rmx = {(r["transformation"], r["draw"]): r for r in T["m_in"].get(rid, [])} \
                if rid else {}
            per = {o: {"tried": True, "seen": False, "attributed": [], "unattributed_own": 0,
                       "unattributed_nonown_pairs": 0, "nonown_only_records": 0,
                       "no_counterpart": 0, "side_rule_errors": 0, "per_transformation": {},
                       "transformations_run": set(), "predicates_run": defaultdict(set)}
                   for o in (2, 3, 4)}
            per[3]["tried"] = bool(dn["has_empty_member"])
            if not dn["has_empty_member"]:
                per[3]["why"] = "no empty member (harness skips oracle 3)"

            def side_attr(build, pairs_):
                """O1/O2: the class's rule holds on exactly one compared side of a flagged pair."""
                t0s = [s for s in (build.get("transform_sql") or []) if s.lstrip().startswith("UPDATE t0")]
                t1 = {r[0]: r[1] for r in (build.get("t1_rows") or [])}
                notes = []
                for i, j, kind in pairs_:
                    try:
                        x0 = side.t0_as_compared(t0rows[i], t0s)
                        y0 = side.t0_as_compared(t0rows[j], t0s)
                        v0 = side.verdict(cls, x0, y0)
                        v1 = side.verdict(cls, t1[i], t1[j]) if i in t1 and j in t1 else "absent"
                    except Exception as exc:  # noqa: BLE001
                        v0, v1 = "rule-error", f"error {type(exc).__name__}: {str(exc)[:120]}"
                    notes.append([i, j, kind, v0, v1])
                    if (v0 == "holds") != (v1 == "holds") and "rule-error" not in (v0, v1) \
                            and v1 != "absent" and not v1.startswith("error"):
                        return True, notes
                return False, notes

            for r in T["q_in"][iid]:
                orc = r["oracle"]
                P = per[orc]
                P["transformations_run"].add(r["transformation"])
                P["predicates_run"][r["transformation"]].add(r["predicate"])
                ownp, nonown = flagged_pairs_q(r, own)
                if bool(ownp) != bool(r["own_flag"]):
                    mismatch += 1
                P["unattributed_nonown_pairs"] += len(nonown)
                if nonown and not ownp:
                    P["nonown_only_records"] += 1
                if not r["own_flag"]:
                    continue
                pos = (orc, r["transformation"], r["draw"], r["predicate"], r["number"])
                notes = None
                if rp:
                    cp = rq.get(pos)
                    via = "o3"
                    if cp is None and orc == 3:
                        cp, via = rq.get((2,) + pos[1:]), "o2 (repaired input has no empty member)"
                    if cp is None:
                        ok = False
                        P["no_counterpart"] += 1
                    else:
                        ok = not cp["own_flag"]
                    notes = {"counterpart": None if cp is None else via,
                             "counterpart_own_flag": None if cp is None else cp["own_flag"]}
                else:
                    ok, sn = side_attr(builds.get((orc, r["transformation"], r["draw"]), {}), ownp)
                    notes = {"sides": sn}
                    P["side_rule_errors"] += sum(1 for x in sn if "rule-error" in x[3:])
                tag = (f"{r['transformation']}#{r['draw']}:{r['predicate']}"
                       + ("" if r["number"] is None else f"@{r['number']}"))
                fl = {"item": d["item"], "class": cls, "oracle": orc, "context": ctx,
                      "transformation": r["transformation"], "draw": r["draw"],
                      "predicate": r["predicate"], "number": r["number"], "flag": tag,
                      "own_pairs": ownp, "attributed": ok, "join": r.get("join"),
                      "index_types": idx_types,
                      "crash": "crash" in (r["status_t0"], r["status_t1"]), **notes}
                flags_f.write(jdump(fl) + "\n")
                pt = P["per_transformation"].setdefault(r["transformation"], {"att": 0, "un": 0})
                if ok:
                    P["seen"] = True
                    P["attributed"].append({"flag": tag, "join": r.get("join"),
                                            "index_types": idx_types})
                    pt["att"] += 1
                else:
                    P["unattributed_own"] += 1
                    pt["un"] += 1
            for r in T["m_in"][iid]:
                P = per[4]
                P["transformations_run"].add(r["transformation"])
                ownp, nonown = flagged_pairs_m(r, own)
                if bool(ownp) != bool(r["own_flag"]):
                    mismatch += 1
                P["unattributed_nonown_pairs"] += len(nonown)
                if nonown and not ownp:
                    P["nonown_only_records"] += 1
                if not r["own_flag"]:
                    continue
                if rp:
                    cp = rmx.get((r["transformation"], r["draw"]))
                    if cp is None:
                        ok = False
                        P["no_counterpart"] += 1
                    else:
                        ok = not cp["own_flag"]
                    notes = {"counterpart_own_flag": None if cp is None else cp["own_flag"]}
                else:
                    ok, sn = side_attr(builds.get((4, r["transformation"], r["draw"]), {}), ownp)
                    notes = {"sides": sn}
                    P["side_rule_errors"] += sum(1 for x in sn if "rule-error" in x[3:])
                tag = f"{r['transformation']}#{r['draw']}:matrix"
                flags_f.write(jdump({"item": d["item"], "class": cls, "oracle": 4, "context": ctx,
                                     "transformation": r["transformation"], "draw": r["draw"],
                                     "flag": tag, "own_pairs": ownp, "attributed": ok,
                                     "index_types": idx_types,
                                     "crash": bool(r["matrix_crash"]), **notes}) + "\n")
                pt = P["per_transformation"].setdefault(r["transformation"], {"att": 0, "un": 0})
                if ok:
                    P["seen"] = True
                    P["attributed"].append({"flag": tag, "index_types": idx_types})
                    pt["att"] += 1
                else:
                    P["unattributed_own"] += 1
                    pt["un"] += 1
            # Affine3D drops of the input's rows (oracles 2 and 3)
            rows_in = {i for p in own for i in p}
            drops = [{"oracle": b["oracle"], "draw": b["draw"],
                      "dropped": sorted(set(b.get("t1_dropped_ids") or []) & rows_in)}
                     for b in T["b_in"][iid] if b["transformation"] == "Affine3D"]
            bad = [b for b in T["b_in"][iid] if b["transform_status"] != "ok"]
            for orc in (2, 3, 4):
                P = per[orc]
                P["transformations_run"] = sorted(P["transformations_run"])
                P["predicates_run"] = {k: sorted(v) for k, v in P["predicates_run"].items()}
                if orc != 4:
                    P["affine3d_input_row_drops"] = [x for x in drops if x["oracle"] == orc
                                                     and x["dropped"]]
                P["builds_not_ok"] = [f"{b['transformation']}#{b['draw']}:{b['transform_status']}"
                                      for b in bad if b["oracle"] == orc]
                P["seconds_context"] = dn["seconds"]
                P["seconds_repaired_context"] = T["done"][rid]["seconds"] if rid else None
                P["crashes"] = dn["crashes"]
                res[f"o{orc}:{ctx}"] = P
        item["results"] = res
        items_f.write(jdump(item) + "\n")
        # ---- N1: the repaired call at d * cos(pi/64)
        if cls == "N1":
            rr = d.get("rule_result") or {}
            for o, r in (rr.get("orders") or {}).items():
                if r.get("verdict") != "holds":
                    continue
                x, y = (m0["a"], m0["b"]) if o == "ab" else (m0["b"], m0["a"])
                for wd in r["evidence"].get("witness_d") or []:
                    q = db.call("pinned", "SELECT ST_DFullyWithin(scc_split_closed_nonsimple("
                                "%(x)s::geometry), %(y)s::geometry, %(d)s * cos(pi()/64))",
                                {"x": x, "y": y, "d": float(wd)})
                    n1_f.write(jdump({"item": d["item"], "input_id": iid, "order": o, "d": wd,
                                      "d_scaled": wd * math.cos(math.pi / 64),
                                      "repaired_call": q["value"][0] if q["ok"] else None,
                                      "error": q["error"],
                                      "turns_false": q["ok"] and q["value"][0] is False}) + "\n")
    for f in (items_f, flags_f, n1_f):
        f.close()
    (ad / "attribution.json").write_text(json.dumps({
        "own_flag_mismatches": mismatch, "drawn": len(drawn),
        "reuse_t0": {ctx: swap[ctx].get("reuse_t0") for ctx in CONTEXTS},
        "predicates": {ctx: swap[ctx]["pred"] for ctx in CONTEXTS},
        "code_sha256": sha256_file(__file__)}, indent=1), encoding="utf-8")
    print(f"attribute: {len(drawn)} items, own_flag mismatches {mismatch}")
    return 0


# =============================================================================================
# measures (host)
# =============================================================================================

def clopper_pearson(k, n, alpha=0.05):
    if n == 0:
        return None, None
    from scipy.stats import beta
    lo = 0.0 if k == 0 else float(beta.ppf(alpha / 2, k, n - k + 1))
    hi = 1.0 if k == n else float(beta.ppf(1 - alpha / 2, k + 1, n - k))
    return round(lo, 4), round(hi, 4)


def cmd_measures(a) -> int:
    out = Path(a.out)
    md = out / "measures"
    md.mkdir(exist_ok=True)
    items = list(read_jsonl(out / "attribution" / "items.jsonl"))
    att = json.loads((out / "attribution" / "attribution.json").read_text(encoding="utf-8"))
    preds = att["predicates"]
    main_rows, trans_rows, side_rows, na_rows = [], [], [], []
    groups = defaultdict(list)
    for it in items:
        lab = "single" if it["pool"] == "single" else f"multi:{it['combo']}"
        groups[(it["class"], it["corpus"], lab)].append(it)
    okeys = ["o1"] + [f"o{o}:{c}" for c in CONTEXTS for o in (2, 3, 4)]
    for (cls, corpus, lab), its in sorted(groups.items()):
        for ok in okeys:
            rs = [it["results"][ok] for it in its if it.get("results", {}).get(ok, {}).get("tried")]
            k = sum(1 for r in rs if r["seen"])
            lo, hi = clopper_pearson(k, len(rs))
            orc, ctx = (ok.split(":") + [None])[:2]
            row = {"class": cls, "corpus": corpus, "pool": lab, "oracle": orc[1:],
                   "context": ctx or "-", "drawn": len(its), "tried": len(rs), "seen": k,
                   "cp95_low": lo, "cp95_high": hi,
                   "unattributed_own": sum(r["unattributed_own"] for r in rs),
                   "unattributed_nonown": sum(r.get("unattributed_nonown_pairs",
                                                    r.get("unattributed_nonown", 0)) for r in rs)}
            if orc != "o1":
                row["no_counterpart"] = sum(r.get("no_counterpart", 0) for r in rs)
                row["side_rule_errors"] = sum(r.get("side_rule_errors", 0) for r in rs)
                row["affine3d_input_row_drops"] = sum(len(r.get("affine3d_input_row_drops", []))
                                                      for r in rs)
                joins = Counter(f.get("join") for r in rs for f in r["attributed"])
                idx = Counter(f"{f['index_types']['t0']}/{f['index_types']['t1']}"
                              for r in rs for f in r["attributed"])
                row["attributed_joins"] = jdump(dict(joins)) if joins else ""
                row["attributed_index_types_t0_t1"] = jdump(dict(idx)) if idx else ""
                # transformations per oracle and context
                trs = sorted({t for r in rs for t in r["transformations_run"]})
                for t in trs:
                    tr = [r for r in rs if t in r["transformations_run"]]
                    kt = sum(1 for r in tr if r["per_transformation"].get(t, {}).get("att"))
                    lo2, hi2 = clopper_pearson(kt, len(tr))
                    trans_rows.append({"class": cls, "corpus": corpus, "pool": lab,
                                       "oracle": orc[1:], "context": ctx, "transformation": t,
                                       "group": "coordinate map" if t in COORD_MAPS else "structural",
                                       "tried": len(tr), "seen": kt, "cp95_low": lo2,
                                       "cp95_high": hi2,
                                       "unattributed_own": sum(r["per_transformation"].get(t, {})
                                                               .get("un", 0) for r in tr)})
                for grp in ("structural", "coordinate map"):
                    ts = [t for t in trs if (t in COORD_MAPS) == (grp == "coordinate map")]
                    kg = sum(1 for r in rs if any(r["per_transformation"].get(t, {}).get("att")
                                                  for t in ts))
                    lo3, hi3 = clopper_pearson(kg, len(rs))
                    row[f"seen_{grp.replace(' ', '_')}"] = kg
                    row[f"cp95_{grp.replace(' ', '_')}"] = f"[{lo3}, {hi3}]" if rs else ""
                # not applicable: transformations whose predicate list has none of the class's
                # flagged predicates (oracles 2 and 3)
                if orc in ("o2", "o3") and preds.get(ctx):
                    fp = {f["flag"].split(":")[1].split("@")[0] for r in rs for f in r["attributed"]}
                    if fp:
                        na = sorted(t for t, pl in preds[ctx].items() if not (set(pl) & fp))
                        na_rows.append({"class": cls, "corpus": corpus, "pool": lab,
                                        "oracle": orc[1:], "context": ctx,
                                        "flagged_predicates": ",".join(sorted(fp)),
                                        "not_applicable": ",".join(na)})
            main_rows.append(row)
    fields = ["class", "corpus", "pool", "oracle", "context", "drawn", "tried", "seen",
              "cp95_low", "cp95_high", "seen_structural", "cp95_structural",
              "seen_coordinate_map", "cp95_coordinate_map", "unattributed_own",
              "unattributed_nonown", "no_counterpart", "side_rule_errors",
              "affine3d_input_row_drops", "attributed_joins", "attributed_index_types_t0_t1"]
    write_csv(md / "seen.csv", [r for r in main_rows if r["pool"] == "single"], fields)
    write_csv(md / "seen-multi.csv", [r for r in main_rows if r["pool"] != "single"], fields)
    write_csv(md / "per-transformation.csv", trans_rows,
              ["class", "corpus", "pool", "oracle", "context", "transformation", "group",
               "tried", "seen", "cp95_low", "cp95_high", "unattributed_own"])
    write_csv(md / "not-applicable.csv", na_rows,
              ["class", "corpus", "pool", "oracle", "context", "flagged_predicates",
               "not_applicable"])
    n1 = [r for r in read_jsonl(out / "attribution" / "n1_cos.jsonl") if r.get("turns_false")]
    write_csv(md / "n1-cos.csv", n1, ["item", "input_id", "order", "d", "d_scaled",
                                      "repaired_call", "error", "turns_false"])
    # per drawn input: what each oracle saw and why, seconds per input and context
    summ = []
    for it in items:
        for ok, r in sorted((it.get("results") or {}).items()):
            summ.append({
                "item": it["item"], "input_id": it["input_id"], "combo": it["combo"],
                "repair": it.get("repair"), "repair_changed": jdump(it.get("repair_changed")),
                "oracle_context": ok, "tried": r.get("tried"), "seen": r.get("seen"),
                "why_not_tried": r.get("why", ""),
                "attributed": "; ".join(sorted({f if isinstance(f, str) else f["flag"]
                                                for f in r.get("attributed", [])}))[:600],
                "unattributed_own": r.get("unattributed_own"),
                "unattributed_nonown": r.get("unattributed_nonown_pairs",
                                             r.get("unattributed_nonown")),
                "no_counterpart": r.get("no_counterpart"),
                "side_rule_errors": r.get("side_rule_errors"),
                "seconds": r.get("seconds_context", r.get("seconds")),
                "seconds_repaired": r.get("seconds_repaired_context", r.get("seconds_repaired")),
                "crashes": r.get("crashes")})
        if not it.get("results"):
            summ.append({"item": it["item"], "input_id": it["input_id"], "combo": it["combo"],
                         "oracle_context": "-", "tried": False,
                         "why_not_tried": it.get("status", "")})
    write_csv(md / "items.csv", summ, ["item", "input_id", "combo", "repair", "repair_changed",
                                       "oracle_context", "tried", "seen", "why_not_tried",
                                       "attributed", "unattributed_own", "unattributed_nonown",
                                       "no_counterpart", "side_rule_errors", "seconds",
                                       "seconds_repaired", "crashes"])
    pools = list(csv.DictReader((out / "draw" / "pools.csv").open(encoding="utf-8")))
    write_csv(md / "exclusions.csv", [{k: p[k] for k in ("class", "corpus", "pool", "norm_keys",
                                                         "drawn", "excluded_inputs")}
                                      for p in pools])
    print(f"measures: {len(main_rows)} rows, {len(trans_rows)} per-transformation rows, "
          f"N1 cos cases {len(n1)}")
    return 0


# =============================================================================================

def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("draw")
    p.add_argument("--reach", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--M", type=int, default=None)
    p = sub.add_parser("plan")
    p.add_argument("--out", required=True)
    p.add_argument("--chunk", type=int, default=6)
    p.add_argument("--only")
    for name in ("prepare", "oracle1"):
        p = sub.add_parser(name)
        p.add_argument("--out", required=True)
        p.add_argument("--chunk", required=True)
    for name in ("attribute", "measures"):
        p = sub.add_parser(name)
        p.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    return {"draw": cmd_draw, "plan": cmd_plan, "prepare": cmd_prepare, "oracle1": cmd_oracle1,
            "attribute": cmd_attribute, "measures": cmd_measures}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())

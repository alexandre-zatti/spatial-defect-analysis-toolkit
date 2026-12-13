"""Q2 attribution and measures: the ledger rules on the flags of runs on fresh seeds.

Host commands (Python of X/.venv; read-only on every input):
  plan     --q2 Q [--work W]       flags of cells 1-3 and their distinct candidate inputs
  plan-check --work W [--per n]    unit-check plan: validation known positives and the
                                   comparison's Q2 records with known classes
  report   --work W                per flag the rules that hold; unmatched flags grouped
  measures --q2 Q [--work W]       per cell and class measures (measures.json, measures.csv)
Container command (runner of compose.attrib.yaml; pinned, before-fix, fix servers):
  run      --work /work --shard i/K   the ledger rules on the distinct inputs of plan.sqlite

Flags (one per item):
- cell 1: X's triage items (tavs.triage.load_items on each lane folder: every violation that X's
  analysis.counted() counts, plus one item per (pair, crashed function)), R11 violations dropped
  (R11 does not count); a crash counts whatever rule was running.
- cell 3: every Spatter record. Discrepancy record: its disagreeing id pairs (the comparison's
  extractor, spatter_extract.py); per pair the candidates are the raw dumped rows of both ids in
  t0 and in t1 (every row combination). Crash record: no query pair; candidates are every
  unordered pair of distinct ids within t0 and within t1 of the seed, tested against the crash
  rules A and Crash1594 only. A record that was not reproduced or failed has no candidate.
- cell 2: every counted violation of the sweep (violations.jsonl, R11 dropped) and one item per
  (pair row, crashed function) (pairs.csv), candidate the swept pair (hex from evals.jsonl).
- Consistency-property crash items and R4 violations (cells 1 and 2) also get the R4-wrapped
  candidates (ST_ForceCollection(a), b) and (a, ST_ForceCollection(b)), as Q1 reach treats E3's
  follow-up inputs.
Rules: as reach/reach.py eval_input: every rule in both argument orders; rule A in
bare mode (rules.rule_a(x, y, False, {})), order ba only when ab does not hold; the other rules
through rules.run_rule; per input and rule, holds > rule-error > does-not-hold over the orders.
A flag meets a rule when one of its candidates does. Flag status: attributed (some rule holds),
rule-error (none holds, some candidate errors on some rule; listed, not attributed), unmatched
(none holds, no error, or no candidate). Unmatched and rule-error flags are grouped by X's triage
pre-group key (rule | sub | function | paths | orientation | arm | type signature); a Spatter
record's key is (spatter-record | transformation | predicate | status | - | - | type signature
of its first pair in t0). Grouping only: no shrinking, replay or class proposal.
Distinct triggering inputs: the normalised unordered key of reach (sha256 of the extended WKB of
ST_Normalize-equivalent shapely.normalize of each geometry, sorted, "lo:hi") over the
candidates on which the class holds.
A file STOP in the work folder stops `run` between inputs (exit 3).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True
csv.field_size_limit(10 ** 9)
IN_CONTAINER = Path("/ledger/scc_ledger").exists()
D = Path(os.environ.get("SCC_DATA_DIR", "data"))
GEN_ROOT = D / "journal-2026-11-09" / "cell1" / "x"
if not GEN_ROOT.exists() and os.environ.get("SCC_X_DIR"):
    GEN_ROOT = Path(os.environ["SCC_X_DIR"])
RULES = ["A", "Crash1594", "B", "V1", "O1", "O2", "N2", "N1"]
CRASH_RULES = ["A", "Crash1594"]
ROOT_OF = {"A": "A", "V1": "empty-member dimension count", "Crash1594":
           "empty-member dimension count", "B": "empty-member dimension count", "O1": "O1",
           "O2": "O2", "N2": "N2", "N1": "N1"}
CELLS = ["cell1", "cell3", "cell2"]
SEED = 20261109
PLAN_SCHEMA = """
CREATE TABLE inputs (idx INTEGER PRIMARY KEY, input_key TEXT UNIQUE, a_text TEXT, b_text TEXT,
  fmt TEXT, wrap TEXT, rules TEXT);
CREATE TABLE flags (flag_id TEXT PRIMARY KEY, cell TEXT, lane INTEGER, kind TEXT, grp TEXT,
  seed TEXT, lane_seconds REAL, detail TEXT, candidates TEXT, rules TEXT, expect TEXT);
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
"""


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


def ikey(a: str, b: str, fmt: str, wrap: str | None) -> str:
    return hashlib.sha256(f"{fmt}|{wrap or '-'}|{a}|{b}".encode()).hexdigest()[:24]


def tr(m: str) -> str:
    return m[0] + m[3] + m[6] + m[1] + m[4] + m[7] + m[2] + m[5] + m[8]


# --- plan ----------------------------------------------------------------------------------------

class Plan:
    def __init__(self, path: Path):
        if path.exists():
            path.unlink()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.executescript(PLAN_SCHEMA)
        self.inputs: dict[str, set] = {}
        self.texts: dict[str, tuple] = {}
        self.c = Counter()

    def cand(self, a: str, b: str, fmt: str, wrap: str | None, rules: list[str]) -> str:
        k = ikey(a, b, fmt, wrap)
        if k not in self.inputs:
            self.inputs[k] = set()
            self.texts[k] = (a, b, fmt, wrap)
        self.inputs[k] |= set(rules)
        return k

    def flag(self, fid, cell, lane, kind, grp, seed, secs, detail, cands, rules, expect=None):
        self.db.execute("INSERT INTO flags VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (fid, cell, lane, kind, grp, seed, secs, jdump(detail),
                         jdump(sorted(set(cands))), ",".join(rules), expect))
        self.c[f"flags_{cell}_{kind}"] += 1
        self.c[f"flags_{cell}_without_candidate"] += not cands

    def close(self, meta: dict) -> dict:
        rows = []
        for i, (k, rs) in enumerate(self.inputs.items()):
            a, b, fmt, wrap = self.texts[k]
            rows.append((i, k, a, b, fmt, wrap, ",".join(r for r in RULES if r in rs)))
        self.db.executemany("INSERT INTO inputs VALUES (?,?,?,?,?,?,?)", rows)
        self.c["inputs"] = len(rows)
        self.db.execute("INSERT INTO meta VALUES ('plan', ?)", (jdump({**meta, "counts": self.c}),))
        self.db.commit()
        self.db.close()
        return dict(self.c)


def x_imports():
    if str(GEN_ROOT) not in sys.path:
        sys.path.insert(0, str(GEN_ROOT))
    import shapely  # noqa: F401
    from tavs import triage  # noqa: E402  (frozen X, read-only)
    return triage


def type_sig_any(a: str, b: str, fmt: str) -> str:
    import shapely
    triage = x_imports()
    try:
        ga, gb = ((shapely.from_wkb(bytes.fromhex(x)) if fmt == "hex" else shapely.from_wkt(x))
                  for x in (a, b))
        return triage._sig(ga) + " / " + triage._sig(gb)
    except Exception:  # noqa: BLE001
        return "unparsable"


def cw_cands(p: Plan, a: str, b: str, fmt: str, wrapped: bool) -> list[str]:
    ks = [p.cand(a, b, fmt, None, RULES)]
    if wrapped:
        ks += [p.cand(a, b, fmt, "a", RULES), p.cand(a, b, fmt, "b", RULES)]
    return ks


# cell 1 -----------------------------------------------------------------------------------------

def cell1_session_offsets(lane_dir: Path) -> dict:
    """session -> (start time, lane seconds before the session)."""
    starts, ends, out, used = {}, {}, {}, 0.0
    for r in read_jsonl(lane_dir / "sessions.jsonl"):
        (starts if r.get("event") == "start" else ends)[r["session"]] = r["t"]
    for k in sorted(starts):
        out[k] = (starts[k], used)
        t1 = ends.get(k)
        if t1 is None:
            hb = lane_dir / f"heartbeat-{k}.json"
            t1 = json.loads(hb.read_text(encoding="utf-8"))["t"] if hb.exists() else starts[k]
        used += max(0.0, t1 - starts[k])
    return out


def plan_cell1(p: Plan, cdir: Path) -> None:
    triage = x_imports()
    for lane_dir in sorted(cdir.glob("lane-*")):
        lane = int(lane_dir.name.split("-")[1])
        if not list(lane_dir.glob("lane*.sqlite")):
            continue
        offs = cell1_session_offsets(lane_dir)
        ptime = {}
        for f in lane_dir.glob("lane*.sqlite"):
            db = sqlite3.connect(f"file:{f.as_posix()}?mode=ro", uri=True)
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='q2_pair_time'").fetchone():
                for pid, t, s in db.execute("SELECT pair_id, t, session FROM q2_pair_time"):
                    st, before = offs.get(s, (t, 0.0))
                    ptime[(f.stem, pid)] = before + (t - st)
            db.close()
        for it in triage.load_items(lane_dir):
            if it["rule"] == "R11":
                p.c["cell1_r11_items_dropped"] += 1
                continue
            wrapped = it["rule"] in ("crash", "R4")
            ks = cw_cands(p, it["a"], it["b"], "wkt", wrapped)
            p.flag(f"cell1:{lane}:{it['item']}", "cell1", lane,
                   "crash" if it["rule"] == "crash" else "violation", it["group"],
                   str(it["seed"]), ptime.get((it["lane"], it["pair_id"])),
                   {k: it[k] for k in ("rule", "sub", "function", "orientation", "arm", "kind",
                                       "idx", "pair_id", "types_sig")}, ks, RULES)


# cell 3 -----------------------------------------------------------------------------------------

class Dumps:
    def __init__(self, root: Path):
        self.root, self.cache = root, {}

    def both(self, seed: str) -> dict:
        """{"t0": {id: [hexewkb, ...]}, "t1": ...}; the last seed read is kept (records come
        seed by seed). Rows with an empty id or a NULL geometry are left out."""
        if seed not in self.cache:
            out = {}
            for t in ("t0", "t1"):
                d = defaultdict(list)
                f = self.root / seed / f"{t}.csv"
                if f.exists():
                    with f.open(newline="", encoding="utf-8") as fh:
                        for r in csv.DictReader(fh):
                            if r["id"] not in ("", None) and r["hexewkb"]:
                                d[int(r["id"])].append(r["hexewkb"])
                out[t] = dict(d)
            self.cache = {seed: out}
        return self.cache[seed]


def rec_time(record: str) -> float | None:
    m = re.match(r"(\d{4}-\d{2}-\d{2}-\d{2}:\d{2}:\d{2})", record or "")
    if not m:
        return None
    return datetime.strptime(m.group(1), "%Y-%m-%d-%H:%M:%S").replace(
        tzinfo=timezone.utc).timestamp()


def iso_ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def spatter_flags(p: Plan, cell: str, records: list[dict], run_root: Path, prefix: str,
                  expect_of=None) -> None:
    dumps = Dumps(run_root)
    summ = {}
    for r in records:
        seed = r["seed"]
        lane = int(seed.split("/")[0].split("-")[1]) if seed.startswith("lane-") else -1
        if seed not in summ:
            sf = run_root / seed / "summary.json"
            summ[seed] = json.loads(sf.read_text(encoding="utf-8")) if sf.exists() else {}
        s = summ[seed]
        secs = None
        t = rec_time(r["record"])
        if t is not None and s.get("start_utc"):
            off = min(max(0.0, t - iso_ts(s["start_utc"])), float(s.get("running_seconds") or 0))
            secs = float(s.get("lane_seconds_at_start") or 0) + off
        tabs = dumps.both(seed)
        cands, rules = [], RULES
        if r.get("kind") == "discrepancy":
            for pr in r.get("pairs") or []:
                for side in ("t0", "t1"):
                    for ha in tabs[side].get(int(pr["a1_id"]), []):
                        for hb in tabs[side].get(int(pr["a2_id"]), []):
                            cands.append(p.cand(ha, hb, "hex", None, RULES))
            first = (r.get("pairs") or [None])[0]
            sig = "-"
            if first:
                ha = tabs["t0"].get(int(first["a1_id"]), [None])[0]
                hb = tabs["t0"].get(int(first["a2_id"]), [None])[0]
                sig = type_sig_any(ha, hb, "hex") if ha and hb else "row missing in t0"
            status = r.get("status")
            grp = " | ".join(["spatter-record", r.get("oracle") or "-", r.get("predicate") or "?",
                              f"{status}:{r.get('stage')}", "-", "-", sig])
            kind = "record"
        else:
            rules = CRASH_RULES
            for side in ("t0", "t1"):
                ids = sorted(tabs[side])
                for i in range(len(ids)):
                    for j in range(i + 1, len(ids)):
                        for ha in tabs[side][ids[i]]:
                            for hb in tabs[side][ids[j]]:
                                cands.append(p.cand(ha, hb, "hex", None, CRASH_RULES))
            grp = " | ".join(["spatter-crash", r.get("oracle") or "-", "-", "-", "-", "-", "-"])
            kind = "record-crash"
        p.flag(f"{prefix}:{seed}:{r['record']}", cell, lane, kind, grp, seed, secs,
               {k: r.get(k) for k in ("record", "kind", "predicate", "oracle", "status", "stage",
                                      "reason", "induce")} | {"n_pairs": len(r.get("pairs") or [])},
               cands, rules, expect_of(r) if expect_of else None)


def plan_cell3(p: Plan, q2: Path) -> None:
    recs = []
    for f in sorted((q2 / "extract").glob("lane-*/records.jsonl")):
        recs += list(read_jsonl(f))
    spatter_flags(p, "cell3", recs, q2 / "cell3", "cell3")


# cell 2 -----------------------------------------------------------------------------------------

def plan_cell2(p: Plan, q2: Path) -> None:
    for ld in sorted((q2 / "cell2").glob("lane-*")):
        lane = int(ld.name.split("-")[1])
        evals = {r["key"]: (r["hex_a"], r["hex_b"]) for r in read_jsonl(ld / "evals.jsonl")}
        seeds = sorted((json.loads(f.read_text(encoding="utf-8"))
                        for f in (ld / "seeds").glob("*.json")),
                       key=lambda s: int(re.sub(r"\D", "", s["seed"].split("/")[1]) or 0))
        cum, tsec = 0.0, {}
        for s in seeds:
            cum += float(s["seconds"])
            tsec[s["seed"]] = cum
        n = 0
        for v in read_jsonl(ld / "violations.jsonl"):
            if not v.get("counted"):
                continue
            if v["rule"] == "R11":
                p.c["cell2_r11_items_dropped"] += 1
                continue
            n += 1
            a, b = evals[v["key"]]
            grp = " | ".join(str(x) for x in (v["rule"], v["sub"], v["function"], v["paths"],
                                              v["orientation"] or "-", "-",
                                              type_sig_any(a, b, "hex")))
            p.flag(f"cell2:{lane}:{v['seed']}:{v['table']}:{v['id_a']}-{v['id_b']}:v{n}", "cell2",
                   lane, "violation", grp, v["seed"], tsec.get(v["seed"]),
                   {k: v.get(k) for k in ("rule", "sub", "function", "orientation", "table",
                                          "id_a", "id_b", "key")},
                   cw_cands(p, a, b, "hex", v["rule"] == "R4"), RULES)
        with (ld / "pairs.csv").open(newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                if r["crash"] in ("", "0", "False") or not r["key"]:
                    continue
                a, b = evals[r["key"]]
                for fn in (r["crash_functions"].split(";") if r["crash_functions"] else
                           ["(unattributed)"]):
                    grp = " | ".join(("crash", "backend crash", fn, "", "-", "-",
                                      type_sig_any(a, b, "hex")))
                    p.flag(f"cell2:{lane}:{r['seed']}:{r['table']}:{r['id_a']}-{r['id_b']}:crash:{fn}",
                           "cell2", lane, "crash", grp, r["seed"], tsec.get(r["seed"]),
                           {"function": fn, "table": r["table"], "id_a": r["id_a"],
                            "id_b": r["id_b"], "key": r["key"], "a_verdict": r["a_verdict"]},
                           cw_cands(p, a, b, "hex", True), RULES)


def cmd_plan(a) -> int:
    q2 = Path(a.q2)
    work = Path(a.work) if a.work else q2 / "attrib"
    p = Plan(work / "plan.sqlite")
    plan_cell1(p, q2 / "cell1")
    plan_cell3(p, q2)
    plan_cell2(p, q2)
    c = p.close({"q2": str(q2), "time": time.strftime("%Y-%m-%dT%H:%M:%S")})
    print("plan", jdump(c), flush=True)
    return 0


def cmd_plan_check(a) -> int:
    """Unit check: validation known positives (per class a sample of --per rows, candidates as
    stored) and the comparison's Q2 records with an assigned class (V1, N1, N2 and the harness
    classes), run through the cell-3 record path on the comparison's dumps."""
    work = Path(a.work)
    p = Plan(work / "plan.sqlite")
    rnd = random.Random(SEED)
    by = defaultdict(list)
    for r in read_jsonl(D / "journal-2026-11-09" / "validation" / "inputs" / "known.jsonl"):
        by[r["set"]].append(r)
    for s in RULES:
        for r in rnd.sample(by[s], min(a.per, len(by[s]))):
            # A positives are X's crash findings: wrapped candidates as for cell-1 crashes
            ks = [k for c in r["candidates"] for k in cw_cands(p, c["a"], c["b"], c["fmt"], s == "A")]
            p.flag(f"known:{s}:{r['row']}", "known", -1, "known", s, None, None,
                   r["source"], ks, RULES, s)
    cls = {}
    with (D / "classify-2026-11-07" / "classes-lead-2026-11-07.csv").open(
            newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            cls[(r["run"], r["case_id"])] = r["class"].split(" ")[0]
    for run, base in (("run1", "comparison-2026-11-07"), ("run2", "comparison-arm2-2026-11-07")):
        rec_class = {}
        with (D / f"{base}-q2" / "merged" / "cases.csv").open(newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                c = cls.get((run, r["case_id"]))
                for m in r["member_records"].split(";"):
                    rec_class[m] = c
        recs = []
        for f in sorted((D / f"{base}-q2").glob("lane-*/records.jsonl")):
            recs += list(read_jsonl(f))
        byc = defaultdict(list)
        for r in recs:
            c = rec_class.get(f"{r['seed']}/{r['record']}")
            if c:
                byc[c].append(r)
        pick = []
        for c in sorted(byc):
            pick += rnd.sample(byc[c], min(a.per, len(byc[c])))
        pick.sort(key=lambda r: (r["seed"], r["record"]))
        spatter_flags(p, f"q2-{run}", pick, D / base, f"q2-{run}",
                      lambda r: rec_class.get(f"{r['seed']}/{r['record']}"))
    c = p.close({"check": True, "per": a.per, "time": time.strftime("%Y-%m-%dT%H:%M:%S")})
    print("plan-check", jdump(c), flush=True)
    return 0


# --- run (container) -----------------------------------------------------------------------------

def norm_key(at: str, bt: str, fmt: str) -> str | None:
    import shapely
    try:
        ks = []
        for t in (at, bt):
            g = shapely.from_wkb(bytes.fromhex(t)) if fmt == "hex" else shapely.from_wkt(t)
            w = shapely.to_wkb(shapely.normalize(g), hex=False, output_dimension=4, byte_order=1,
                               include_srid=False, flavor="extended")
            ks.append(hashlib.sha256(w).hexdigest())
        lo, hi = sorted(ks)
        return f"{lo}:{hi}"
    except Exception:  # noqa: BLE001
        return None


def combine(vs: list[str]) -> str:
    if "holds" in vs:
        return "holds"
    if "rule-error" in vs:
        return "rule-error"
    return "does-not-hold"


def eval_input(rules_mod, db, inp: dict) -> dict:
    a, b, fmt, wrap = inp["a_text"], inp["b_text"], inp["fmt"], inp["wrap"]
    rec = {"input_key": inp["input_key"], "verdicts": {}, "results": {}, "wrap": wrap}
    t_in = time.perf_counter()
    if wrap:
        x = "ST_ForceCollection(%(a)s::geometry)" if wrap == "a" else "%(a)s::geometry"
        y = "ST_ForceCollection(%(b)s::geometry)" if wrap == "b" else "%(b)s::geometry"
        r = db.call("pinned", f"SELECT encode(ST_AsEWKB({x}), 'hex'), encode(ST_AsEWKB({y}), 'hex')",
                    {"a": a, "b": b})
        if not r["ok"]:
            rec["wrap_error"] = {"crash": r["crash"], "error": r["error"], "message": r["message"]}
            for rule in inp["rules"].split(","):
                rec["verdicts"][rule] = "rule-error"
            return rec
        a, b, fmt = r["value"][0], r["value"][1], "hex"
    rec["norm_key"] = norm_key(a, b, fmt)
    for rule in [x for x in inp["rules"].split(",") if x]:
        t0 = time.perf_counter()
        per = {}
        for o, (x, y) in (("ab", (a, b)), ("ba", (b, a))):
            if rule == "A":
                if o == "ba" and per["ab"]["verdict"] == "holds":
                    per[o] = {"verdict": "not-run", "reason": "order ab holds"}
                    continue
                try:
                    per[o] = rules_mod.rule_a(x, y, False, {})
                except Exception as exc:  # noqa: BLE001
                    per[o] = rules_mod.res("rule-error",
                                           f"harness: {type(exc).__name__}: {str(exc)[:300]}")
            else:
                per[o] = rules_mod.run_rule(rule, x, y, fmt)
        rec["verdicts"][rule] = combine([per[o]["verdict"] for o in per])
        rec["results"][rule] = {"orders": {o: {"verdict": v["verdict"], "reason": v.get("reason")}
                                           for o, v in per.items()},
                                "seconds": round(time.perf_counter() - t0, 3)}
    rec["seconds"] = round(time.perf_counter() - t_in, 3)
    return rec


def cmd_run(a) -> int:
    if "/ledger" not in sys.path:
        sys.path.insert(0, "/ledger")   # python -I ignores PYTHONPATH
    from scc_ledger import db, rules as rules_mod
    work = Path(a.work)
    vers = {t: db.setup(t) for t in ("pinned", "before", "fix")}
    si, sn = (int(x) for x in a.shard.split("/"))
    rdir = work / "results"
    rdir.mkdir(exist_ok=True)
    dest = rdir / f"r-{si:02d}of{sn:02d}.jsonl"
    done = {r["input_key"] for r in read_jsonl(dest)}
    q = sqlite3.connect(f"file:{(work / 'plan.sqlite').as_posix()}?mode=ro", uri=True)
    cols = ["idx", "input_key", "a_text", "b_text", "fmt", "wrap", "rules"]
    todo = [dict(zip(cols, r)) for r in q.execute(
        f"SELECT {','.join(cols)} FROM inputs WHERE idx % ? = ? ORDER BY idx", (sn, si))
        if r[1] not in done]
    q.close()
    (rdir / f"r-{si:02d}of{sn:02d}.versions.json").write_text(
        json.dumps({"versions": vers}, indent=1), encoding="utf-8")
    print(f"run shard {si}/{sn}: {len(done)} done, {len(todo)} to evaluate", flush=True)
    t0 = time.time()
    with dest.open("a", encoding="utf-8") as fh:
        for i, inp in enumerate(todo, 1):
            if (work / "STOP").exists():
                print("STOP file found", flush=True)
                return 3
            rec = eval_input(rules_mod, db, inp)
            fh.write(jdump(rec) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
            if i % 25 == 0 or i == len(todo):
                print(f"[{i}/{len(todo)}] {time.time() - t0:.0f} s; {rec['verdicts']}", flush=True)
    (rdir / f"r-{si:02d}of{sn:02d}.done").write_text(
        jdump({"n": len(todo), "seconds": round(time.time() - t0, 1)}), encoding="utf-8")
    return 0


# --- report --------------------------------------------------------------------------------------

def load_results(work: Path) -> dict:
    res = {}
    for f in sorted((work / "results").glob("*.jsonl")):
        for r in read_jsonl(f):
            res[r["input_key"]] = r
    return res


def flag_rows(work: Path):
    q = sqlite3.connect(f"file:{(work / 'plan.sqlite').as_posix()}?mode=ro", uri=True)
    cols = ["flag_id", "cell", "lane", "kind", "grp", "seed", "lane_seconds", "detail",
            "candidates", "rules", "expect"]
    for r in q.execute(f"SELECT {','.join(cols)} FROM flags ORDER BY rowid"):
        yield dict(zip(cols, r))
    q.close()


def attribute(f: dict, res: dict) -> dict:
    cands = json.loads(f["candidates"])
    rules = [r for r in f["rules"].split(",") if r]
    held, errs, missing, trig = [], [], 0, defaultdict(set)
    for rule in rules:
        vs = []
        for k in cands:
            r = res.get(k)
            if r is None:
                missing += 1
                vs.append("missing")
                continue
            v = r["verdicts"].get(rule, "missing")
            vs.append(v)
            if v == "holds" and r.get("norm_key"):
                trig[rule].add(r["norm_key"])
        if "holds" in vs:
            held.append(rule)
        elif "rule-error" in vs:
            errs.append(rule)
    status = ("attributed" if held else "rule-error" if errs else
              "pending" if missing else "unmatched")
    return {"held": held, "errors": errs, "status": status, "triggering": trig,
            "missing_results": missing}


def cmd_report(a) -> int:
    work = Path(a.work)
    res = load_results(work)
    out = []
    groups = defaultdict(lambda: defaultdict(Counter))
    check = defaultdict(Counter)
    with (work / "attribution.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["flag_id", "cell", "lane", "kind", "seed", "lane_seconds", "status",
                    "rules_hold", "rules_error", "n_candidates", "expect", "group"])
        for f in flag_rows(work):
            at = attribute(f, res)
            w.writerow([f["flag_id"], f["cell"], f["lane"], f["kind"], f["seed"],
                        f["lane_seconds"], at["status"], ";".join(at["held"]),
                        ";".join(at["errors"]), len(json.loads(f["candidates"])), f["expect"],
                        f["grp"]])
            if at["status"] in ("unmatched", "rule-error"):
                groups[f["cell"]][f["grp"]][at["status"]] += 1
            if f["expect"]:
                e = f["expect"]
                check[(f["cell"], e)]["flags"] += 1
                check[(f["cell"], e)][f"status_{at['status']}"] += 1
                check[(f["cell"], e)]["expected_class_holds"] += e in at["held"]
                for r in at["held"]:
                    check[(f["cell"], e)][f"holds_{r}"] += 1
    with (work / "unmatched-groups.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["cell", "group", "unmatched_flags", "rule_error_flags"])
        for cell in sorted(groups):
            for g, c in sorted(groups[cell].items(), key=lambda x: -sum(x[1].values())):
                w.writerow([cell, g, c["unmatched"], c["rule-error"]])
    rep = {"results": len(res),
           "unmatched_groups": {c: len(g) for c, g in groups.items()},
           "check": {f"{c}|{e}": dict(v) for (c, e), v in sorted(check.items())}}
    (work / "report.json").write_text(json.dumps(rep, indent=1), encoding="utf-8")
    print(json.dumps(rep, indent=1), flush=True)
    return 0


# --- measures ------------------------------------------------------------------------------------

def throughput(q2: Path) -> dict:
    out = {}
    # cell 1: pairs stored and lane seconds per lane
    c1 = {}
    for ld in sorted((q2 / "cell1").glob("lane-*")):
        n = 0
        for f in ld.glob("lane*.sqlite"):
            db = sqlite3.connect(f"file:{f.as_posix()}?mode=ro", uri=True)
            n += db.execute("SELECT count(*) FROM campaign_pairs").fetchone()[0]
            hx = db.execute("SELECT count(*) FROM campaign_pairs WHERE harness_exception = 1"
                            ).fetchone()[0]
            ge = db.execute("SELECT count(*) FROM gen_errors").fetchone()[0]
            db.close()
        offs = cell1_session_offsets(ld)
        secs = 0.0
        st = ld / "lane-status.json"
        if st.exists():
            secs = json.loads(st.read_text(encoding="utf-8")).get("lane_seconds", 0.0)
        c1[ld.name] = {"pairs": n, "lane_seconds": secs, "sessions": len(offs),
                       "harness_exception_pairs": hx, "gen_errors": ge,
                       "status": json.loads(st.read_text(encoding="utf-8")).get("status")
                       if st.exists() else None}
    out["cell1"] = c1
    # cell 3: Spatter lane summaries
    c3 = {}
    for ld in sorted((q2 / "cell3").glob("lane-*")):
        lj = ld / "lane.json"
        c3[ld.name] = json.loads(lj.read_text(encoding="utf-8")) if lj.exists() else {}
        c3[ld.name].pop("env", None)
    out["cell3"] = c3
    # cell 2: sweep seeds and lane time
    c2 = {}
    for ld in sorted((q2 / "cell2").glob("lane-*")):
        rows = secs = 0
        for f in (ld / "seeds").glob("*.json"):
            s = json.loads(f.read_text(encoding="utf-8"))
            rows += len(s["rows"])
            secs += s["seconds"]
        lt = list(read_jsonl(ld / "lane-time.jsonl"))
        vs = ld / "validity-summary.json"
        c2[ld.name] = {"pair_rows": rows, "sweep_seed_seconds": round(secs, 1),
                       "driver_seconds": {s: round(sum(x["seconds"] for x in lt
                                                       if x["step"] == s), 1)
                                          for s in ("eval", "replay")},
                       "validity": json.loads(vs.read_text(encoding="utf-8"))["counts"]
                       if vs.exists() else None}
    out["cell2"] = c2
    return out


def harness_errors(q2: Path, thr: dict) -> dict:
    """Seeds stopped by harness errors (operational-failure rule: more than 20% of seeds)."""
    out = {}
    # cell 1: a seed is stopped when its lane ended in an error (not finished, not budget) with
    # the seed unfinished; pairs with a harness exception are counted as skipped pairs.
    seeds_total = stopped = 0
    hx = pairs = 0
    for ld in sorted((q2 / "cell1").glob("lane-*")):
        info = thr["cell1"].get(ld.name, {})
        hx += info.get("harness_exception_pairs", 0)
        pairs += info.get("pairs", 0)
        lane_seeds = []
        for r in read_jsonl(ld / "sessions.jsonl"):
            if r.get("event") == "start":
                lane_seeds = r["seeds"]
        seeds_total += len(lane_seeds)
        if info.get("status") not in ("finished", "budget"):
            done = Counter()
            for f in ld.glob("lane*.sqlite"):
                db = sqlite3.connect(f"file:{f.as_posix()}?mode=ro", uri=True)
                for s, n in db.execute("SELECT seed, count(*) FROM campaign_pairs GROUP BY seed"):
                    done[s] = n
                db.close()
            stopped += sum(1 for s in lane_seeds if done[s] < 8 * 8000)
    out["cell1"] = {"seeds": seeds_total, "stopped_by_harness": stopped,
                    "harness_exception_pairs": hx, "pairs": pairs}
    # cell 3: a seed stopped by a harness error: its query loop did not finish and it was not
    # cut by the budget or stopped by a signal (timeouts and non-zero exits included)
    n = st = sk = cp = 0
    for sf in sorted((q2 / "cell3").glob("lane-*/seed-*/summary.json")):
        s = json.loads(sf.read_text(encoding="utf-8"))
        n += 1
        st += (not s.get("query_loop_finished") and not s.get("cut_by_budget")
               and not s.get("stopped_by_signal"))
        sk += int(s.get("pairs_skipped") or 0)
        cp += int(s.get("pairs_completed") or 0)
    out["cell3"] = {"seeds": n, "stopped_by_harness": st, "pairs_skipped": sk,
                    "pairs_completed": cp}
    # cell 2: seeds whose sweep did not finish (no seeds/*.json) and pair rows with an error
    n = st = er = 0
    for ld in sorted((q2 / "cell2").glob("lane-*")):
        lane = ld.name
        want = {f"{lane}/{p.name}" for p in (q2 / "cell3" / lane).glob("seed-*")
                if (p / "t0.csv").exists() and (p / "t1.csv").exists()}
        have = {json.loads(f.read_text(encoding="utf-8"))["seed"] for f in (ld / "seeds").glob("*.json")}
        n += len(want)
        st += len(want - have)
        if (ld / "pairs.csv").exists():
            with (ld / "pairs.csv").open(newline="", encoding="utf-8") as fh:
                er += sum(1 for r in csv.DictReader(fh) if r["error"])
    out["cell2"] = {"seeds": n, "not_swept": st, "pair_rows_with_error": er}
    for c, v in out.items():
        tot = v.get("seeds") or 0
        stp = v.get("stopped_by_harness", v.get("not_swept", 0))
        v["operational_failure"] = bool(tot) and stp / tot > 0.2
    return out


def cmd_measures(a) -> int:
    q2 = Path(a.q2)
    work = Path(a.work) if a.work else q2 / "attrib"
    res = load_results(work)
    per = {c: {r: {"flags": 0, "lanes": set(), "first": {}, "trig": set()} for r in RULES}
           for c in CELLS}
    status = defaultdict(Counter)
    for f in flag_rows(work):
        if f["cell"] not in per:
            continue
        at = attribute(f, res)
        status[f["cell"]][at["status"]] += 1
        for r in at["held"]:
            m = per[f["cell"]][r]
            m["flags"] += 1
            m["lanes"].add(f["lane"])
            t = f["lane_seconds"]
            if t is not None and (f["lane"] not in m["first"] or t < m["first"][f["lane"]]):
                m["first"][f["lane"]] = t
            m["trig"] |= at["triggering"][r]
    groups = defaultdict(set)
    if (work / "unmatched-groups.csv").exists():
        with (work / "unmatched-groups.csv").open(newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                groups[r["cell"]].add(r["group"])
    thr = throughput(q2)
    he = harness_errors(q2, thr)
    rows, cells = [], {}
    for c in CELLS:
        det = [r for r in RULES if per[c][r]["flags"]]
        cells[c] = {"classes_detected": det, "n_classes": len(det),
                    "root_causes_detected": sorted({ROOT_OF[r] for r in det}),
                    "n_root_causes": len({ROOT_OF[r] for r in det}),
                    "flag_status": dict(status[c]), "unmatched_groups": len(groups[c]),
                    "harness_errors": he.get(c), "throughput": thr.get(c)}
        for r in RULES:
            m = per[c][r]
            rows.append({"cell": c, "class": r, "detected": bool(m["flags"]),
                         "attributed_flags": m["flags"], "lanes_of_5": len(m["lanes"]),
                         "lanes": ";".join(str(x) for x in sorted(m["lanes"])),
                         "first_flag_lane_seconds": jdump({str(k): round(v, 1) for k, v in
                                                           sorted(m["first"].items())}),
                         "distinct_triggering_inputs": len(m["trig"])})
    with (work / "measures.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    (work / "measures.json").write_text(json.dumps({"cells": cells, "per_class": rows},
                                                   indent=1, default=str), encoding="utf-8")
    print(json.dumps(cells, indent=1, default=str), flush=True)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["plan", "plan-check", "run", "report", "measures"])
    ap.add_argument("--q2", default=str(D / "journal-2026-11-09" / "q2"))
    ap.add_argument("--work", default=None)
    ap.add_argument("--shard", default="0/1")
    ap.add_argument("--per", type=int, default=8)
    a = ap.parse_args(argv)
    if a.cmd in ("run", "report", "plan-check") and not a.work:
        a.work = "/work" if IN_CONTAINER else str(Path(a.q2) / "attrib")
    return {"plan": cmd_plan, "plan-check": cmd_plan_check, "run": cmd_run,
            "report": cmd_report, "measures": cmd_measures}[a.cmd](a)


if __name__ == "__main__":
    raise SystemExit(main())

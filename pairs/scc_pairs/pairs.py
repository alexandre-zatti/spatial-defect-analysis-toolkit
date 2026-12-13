"""Pair evaluator over Spatter's per-seed dumps (t0.csv, t1.csv: id, valid, hexewkb).

  python -m scc_pairs.pairs eval   --run-root /runs --out /out [--seeds GLOB ...] [--pairs FILE]
                                   [--run-label L]
  python -m scc_pairs.pairs replay --out /out          (needs pinned, before and fix up)
  python -m scc_pairs.pairs report --out /out

eval    For each seed folder (lane-*/seed-*, filtered by --seeds globs on that relative path) and
        each table, every unordered pair of distinct rows with id_a < id_b where both rows are
        valid (valid = t, non-NULL geometry); or, with --pairs, only the listed pairs (CSV:
        seed, table, id_a, id_b; argument order as listed, validity recorded, not filtered).
        Each pair: WKT from the stored bytes by the matcher's method (scc_match.r3.wkt_from_ewkb:
        must give back the same bytes), X's Pair(coord='int', kind='overlay'), X's
        tavs.triage.eval_pair(target, pair, index_join=True) on the pinned server. kind
        'overlay' runs exactly what kind 'predicate' runs (R1-R4, plus R5 on valid
        point/polygon pairs) and, on valid pairs of equal dimension 1 or 2, R5-R12
        (tavs/rules.py:862-871); kind is read nowhere else. Then the B rule's pair-level part
        (scc_match.r3.pair_rule, unchanged) for Contains and Within in both argument orders,
        on pairs with an EMPTY member; pair_rule is skipped (recorded as step "precheck") for
        a (predicate, order) where this evaluation shows no R3 violation, since its step 3c
        would reject. Identical (hex_a, hex_b) pairs are evaluated once per output folder.
        Writes evals.jsonl (one line per evaluated pair) and seeds/<lane>__<seed>.json
        (one per finished seed; a seed with a file is skipped on restart), and
        pending-replay.txt (number of crashed pairs without an A verdict).
replay  The A rule's pair-level part for every crashed pair without a verdict: X's
        tavs.triage.crash_probes for each crashed function, sent with tavs.triage.run_probe on
        pinned, before-fix and fix (fresh session per probe, recovery wait after a crash).
        Verdict A when some probe crashes on pinned and on before-fix and does not crash on
        fix; otherwise crash-other. Writes replay.jsonl.
report  pairs.csv, violations.jsonl, summary.json from the files above.

A file STOP in --out makes eval and replay stop cleanly between seeds (exit code 3).
"""
from __future__ import annotations

import argparse
import csv
import fnmatch
import hashlib
import json
import os
import re
import sys
import time
import traceback
from collections import Counter
from pathlib import Path

import numpy as np
import psycopg
import shapely

from scc_match import pg, r3  # r3 puts X (SCC_X) on sys.path
from scc_match.seedio import read_csv
from tavs.analysis import counted
from tavs.db import classify_error
from tavs.pair import Pair
from tavs.rules import PREDICATE_RULES, crash_list
from tavs.triage import _vdict, crash_probes, eval_pair, run_probe

B_PREDS = ("Contains", "Within")
EXIT_STOPPED = 3


# --- small helpers -------------------------------------------------------------------------------

def key_of(a_hex: str, b_hex: str) -> str:
    return hashlib.sha256(f"{a_hex.upper()}:{b_hex.upper()}".encode()).hexdigest()[:24]


def jdump(obj) -> str:
    return json.dumps(obj, default=str, ensure_ascii=False, separators=(",", ":"))


def read_jsonl(path: Path) -> list[dict]:
    out = []
    if not path.exists():
        return out
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass  # a line cut by an interrupted run; that pair is evaluated again
    return out


def open_append(path: Path):
    """Append handle; a last line without newline (interrupted write) is closed first."""
    if path.exists() and path.stat().st_size:
        with path.open("rb") as fh:
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                with path.open("ab") as fa:
                    fa.write(b"\n")
    return path.open("a", encoding="utf-8")


def write_atomic(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def all_int(a_hex: str, b_hex: str) -> bool:
    xy = [shapely.get_coordinates(shapely.from_wkb(bytes.fromhex(h))) for h in (a_hex, b_hex)]
    xy = [x for x in xy if len(x)]
    if not xy:
        return True
    v = np.vstack(xy)
    return bool(np.isfinite(v).all() and (v == np.round(v)).all())


def stopped(out: Path) -> bool:
    return (out / "STOP").exists()


class Pinned:
    """Own connection to the pinned server's work database (nyc, with scc_has_empty_member).
    A backend crash ends every connection, so it is checked before each use."""

    def __init__(self):
        self.c = None

    def get(self):
        for attempt in (0, 1):
            try:
                if self.c is None or self.c.closed or self.c.broken:
                    self.c = pg.connect("pinned")
                self.c.execute("SELECT 1")
                return self.c
            except psycopg.Error:
                try:
                    if self.c is not None:
                        self.c.close()
                except Exception:  # noqa: BLE001
                    pass
                self.c = None
                if attempt:
                    raise
                pg.wait_ready("pinned")


# --- seed input ---------------------------------------------------------------------------------

def seed_folders(run_root: Path, globs: list[str] | None) -> list[str]:
    rels = sorted(f"{p.parent.name}/{p.name}" for p in run_root.glob("lane-*/seed-*")
                  if (p / "t0.csv").exists() and (p / "t1.csv").exists())
    if globs:
        rels = [r for r in rels if any(fnmatch.fnmatch(r, g) for g in globs)]

    def k(r):
        lane, seed = r.split("/")
        return (lane, int(re.sub(r"\D", "", seed) or 0))
    return sorted(rels, key=k)


def all_pairs(rows: list[tuple]) -> tuple[list[tuple], dict]:
    """Unordered pairs of distinct rows (id_a < id_b), both valid and non-NULL."""
    rows = sorted([r for r in rows if r[0] is not None], key=lambda r: r[0])
    n = len(rows)
    ok = [r for r in rows if r[1] is True and r[2]]
    n_inv = sum(1 for r in rows if r[1] is not True)
    total = n * (n - 1) // 2
    usable = len(ok) * (len(ok) - 1) // 2
    valid_rows = n - n_inv
    excl_validity = total - valid_rows * (valid_rows - 1) // 2
    pairs = [(ok[i], ok[j]) for i in range(len(ok)) for j in range(i + 1, len(ok))
             if ok[i][0] < ok[j][0]]
    return pairs, {"rows": n, "valid_rows": valid_rows, "pairs_total": total,
                   "excluded_validity": excl_validity,
                   "excluded_null_geom": total - excl_validity - usable,
                   "pairs_taken": len(pairs)}


def read_pair_list(path: Path, seeds: list[str]) -> dict[str, list[tuple]]:
    """{seed rel path: [(table, id_a, id_b)]}. `seed` may be 'lane-i/seed-n', 'seed-n' or 'n'."""
    by_name: dict[str, list[str]] = {}
    for s in seeds:
        by_name.setdefault(s.split("/")[1], []).append(s)
    out: dict[str, list[tuple]] = {}
    with path.open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            s = r["seed"].strip()
            if "/" in s:
                rel = [s] if s in seeds else []
            else:
                rel = by_name.get(s if s.startswith("seed-") else f"seed-{s}", [])
            if len(rel) != 1:
                raise SystemExit(f"pair list: seed {s!r} matches {len(rel)} seed folders")
            out.setdefault(rel[0], []).append((r["table"].strip(), int(r["id_a"]),
                                               int(r["id_b"])))
    return out


# --- one pair -----------------------------------------------------------------------------------

def crash_info(ev) -> dict:
    """Crashes seen while evaluating: X's crash list (lone, prepared and overlay statements)
    plus index-join crashes (stage batch:<P>:<o>), which X keeps as outcomes only."""
    outs = [o for o in ev.outcomes if o.kind == "crash"]
    fns = set(crash_list(ev))
    for o in outs:
        m = re.fullmatch(r"batch:(\w+):(ab|ba)", o.stage)
        if m:
            fns.add(f"ST_{m.group(1)}")
    return {"crash": bool(outs) or bool(fns), "functions": sorted(fns),
            "stages": [o.stage for o in outs],
            "messages": [o.message[:300] for o in outs]}


def b_part(pin: Pinned, rec: dict, a_hex: str, b_hex: str) -> dict:
    if not rec["has_empty"]:
        return {"verdict": "n/a", "calls": []}
    calls = []
    for pred in B_PREDS:
        for order in ("ab", "ba"):
            flagged = any(v["rule"] == "R3" and v["function"] == pred
                          and v["orientation"] == order for v in rec["violations"])
            if not flagged:
                calls.append({"pred": pred, "order": order, "accepted": False,
                              "step": "precheck",
                              "reason": "no R3 violation for this predicate and order"})
                continue
            x, y = (a_hex, b_hex) if order == "ab" else (b_hex, a_hex)
            try:
                res = r3.pair_rule(pin.get(), x, y, pred)
                calls.append({"pred": pred, "order": order, "accepted": res["accepted"],
                              "step": res["step"], "reason": res["reason"],
                              "detail": {k: res.get(k) for k in
                                         ("a_clean", "b_clean", "has_empty_member",
                                          "r3_before", "r3_after")}})
            except Exception as exc:  # noqa: BLE001
                calls.append({"pred": pred, "order": order, "accepted": False,
                              "step": "error", "reason": f"{type(exc).__name__}: {exc}"[:500]})
    return {"verdict": "B" if any(c["accepted"] for c in calls) else "not-B", "calls": calls}


def evaluate_pair(pin: Pinned, a_hex: str, b_hex: str) -> dict:
    t0 = time.perf_counter()
    rec = {"key": key_of(a_hex, b_hex), "hex_a": a_hex, "hex_b": b_hex, "error": None,
           "violations": [], "crash": {"crash": False, "functions": [], "stages": [],
                                       "messages": []},
           "has_empty": None, "all_int": None, "b_rule": {"verdict": "", "calls": []},
           "a_rule": {"verdict": ""}}
    try:
        conn = pin.get()
        a_wkt, how_a = r3.wkt_from_ewkb(conn, a_hex)
        b_wkt, how_b = r3.wkt_from_ewkb(conn, b_hex)
        rec.update(wkt_a=a_wkt, wkt_b=b_wkt, wkt_from=[how_a, how_b])
        rec["all_int"] = all_int(a_hex, b_hex)
        rec["has_empty"] = bool(conn.execute(
            "SELECT scc_has_empty_member(%s::geometry) OR scc_has_empty_member(%s::geometry)",
            (a_hex, b_hex)).fetchone()[0])
        if a_wkt is None or b_wkt is None:
            rec["error"] = f"no exact WKT ({how_a}; {how_b})"
            return rec
        pair = Pair(a=a_wkt, b=b_wkt, coord="int", kind="overlay", source="scc-pairs")
        ev = eval_pair(r3.target(), pair, True)
        rec["violations"] = [dict(_vdict(v), counted=counted(_vdict(v))) for v in ev.violations]
        rec["crash"] = crash_info(ev)
        rec["rules_run"] = ev.rules_run
        rec["tiers"] = ev.info.get("tiers")
        rec["outcomes"] = Counter(o.kind for o in ev.outcomes)
        rec["outcome_notes"] = [{"stage": o.stage, "kind": o.kind, "message": o.message[:200]}
                                for o in ev.outcomes
                                if o.kind not in ("not_applicable", "skipped")][:20]
        if rec["crash"]["crash"]:
            rec["a_rule"] = {"verdict": "pending"}
        rec["b_rule"] = b_part(pin, rec, a_hex, b_hex)
    except Exception as exc:  # noqa: BLE001
        rec["error"] = f"{type(exc).__name__}: {exc}"[:800]
        rec["traceback"] = traceback.format_exc()[-2000:]
    finally:
        rec["seconds"] = round(time.perf_counter() - t0, 4)
    return rec


# --- eval ----------------------------------------------------------------------------------------

def cmd_eval(a) -> int:
    out = Path(a.out)
    (out / "seeds").mkdir(parents=True, exist_ok=True)
    run_root = Path(a.run_root)
    seeds = seed_folders(run_root, a.seeds)
    listed = read_pair_list(Path(a.pairs), seeds) if a.pairs else None
    if listed is not None:
        seeds = [s for s in seeds if s in listed]
    known = {r["key"]: r for r in read_jsonl(out / "evals.jsonl")}
    pending = {k for k, r in known.items() if (r.get("a_rule") or {}).get("verdict") == "pending"}
    pg.ensure_work_db("pinned")
    pin = Pinned()
    fh = open_append(out / "evals.jsonl")
    print(f"eval: {len(seeds)} seed folders, {len(known)} pairs already evaluated", flush=True)
    try:
        for n, rel in enumerate(seeds, 1):
            sfile = out / "seeds" / (rel.replace("/", "__") + ".json")
            if sfile.exists():
                continue
            if stopped(out):
                print("eval: STOP file found; stopping", flush=True)
                return EXIT_STOPPED
            t_seed = time.perf_counter()
            folder = run_root / rel
            rows_out, excluded = [], {}
            new = hits = 0
            for table in ("t0", "t1"):
                rows = read_csv(folder / f"{table}.csv")
                if listed is None:
                    todo, excluded[table] = all_pairs(rows)
                else:
                    by_id = {r[0]: r for r in rows}
                    todo = []
                    for t, ia, ib in listed[rel]:
                        if t != table:
                            continue
                        ra, rb = by_id.get(ia), by_id.get(ib)
                        if ra is None or rb is None:
                            rows_out.append({"table": table, "id_a": ia, "id_b": ib,
                                             "key": None, "cached": False,
                                             "error": "id not in table"})
                            continue
                        todo.append((ra, rb))
                for ra, rb in todo:
                    row = {"table": table, "id_a": ra[0], "id_b": rb[0], "valid_a": ra[1],
                           "valid_b": rb[1], "error": None}
                    if not ra[2] or not rb[2]:
                        rows_out.append(dict(row, key=None, cached=False,
                                             error="NULL geometry"))
                        continue
                    k = key_of(ra[2], rb[2])
                    if k in known:
                        hits += 1
                        rows_out.append(dict(row, key=k, cached=True))
                        continue
                    rec = evaluate_pair(pin, ra[2], rb[2])
                    rec["first_seen"] = {"seed": rel, "table": table, "id_a": ra[0],
                                         "id_b": rb[0]}
                    fh.write(jdump(rec) + "\n")
                    fh.flush()
                    known[k] = {"key": k}
                    new += 1
                    if rec["a_rule"]["verdict"] == "pending":
                        pending.add(k)
                    rows_out.append(dict(row, key=k, cached=False))
            os.fsync(fh.fileno())
            secs = round(time.perf_counter() - t_seed, 3)
            write_atomic(sfile, jdump({"run": a.run_label, "seed": rel, "rows": rows_out,
                                       "excluded": excluded, "evaluated": new,
                                       "cache_hits": hits, "seconds": secs,
                                       "pair_list": bool(listed)}))
            write_atomic(out / "pending-replay.txt", f"{len(pending)}\n")
            print(f"[{n}/{len(seeds)}] {rel}: {len(rows_out)} pairs, {new} evaluated, "
                  f"{hits} cached, {secs:.1f} s, pending replay {len(pending)}", flush=True)
    finally:
        fh.close()
    write_atomic(out / "pending-replay.txt", f"{len(pending)}\n")
    return 0


# --- replay (A, pair level) ---------------------------------------------------------------------

class _Res:
    def __init__(self, rows=None, error=None, message=None):
        self.rows, self.error, self.message = rows, error, message


class HostTarget:
    """Duck-typed stand-in for X's Target in `run_probe` (X's Target is bound to 127.0.0.1):
    one fresh session per statement on the given compose service, X's error classification,
    the matcher's crash test and recovery wait."""

    def __init__(self, label: str):
        self.label = self.name = label

    def run(self, sql, params=None):
        conn = None
        try:
            conn = pg.connect(self.label, timeout_ms=pg.REPLAY_TIMEOUT_MS)
            rows = conn.execute(sql, params).fetchall()
            return _Res(rows=rows)
        except Exception as exc:  # noqa: BLE001
            kind = classify_error(exc)
            if conn is not None and pg.is_crash(exc, conn):
                kind = "crash"
            msg = str(exc).strip()[:600]
            if kind == "crash":
                msg += f" | ready again after {pg.wait_ready(self.label):.1f} s"
            return _Res(error=kind, message=msg)
        finally:
            try:
                if conn is not None:
                    conn.close()
            except Exception:  # noqa: BLE001
                pass


def replay_one(rec: dict, targets: dict) -> dict:
    probes = []
    for fn in rec["crash"]["functions"]:
        item = {"function": fn, "raw": {"pattern_stages": rec["crash"]["stages"]}}
        probes += crash_probes(item)
    res = []
    for pr in probes:
        row = {"fn": pr["fn"], "o": pr["o"], "wrap": pr.get("wrap"), "sql": pr["sql"]}
        for lab, t in targets.items():
            r = run_probe(t, pr, rec["wkt_a"], rec["wkt_b"])
            row[lab] = {"crash": r.error == "crash", "error": r.error,
                        "value": (r.rows[0][0] if r.rows else None) if r.error is None else None,
                        "message": r.message}
        res.append(row)
        if row["pinned"]["crash"] and row["before"]["crash"] and not row["fix"]["crash"]:
            break  # the verdict is A; the remaining probes cannot change it
    a_probes = [p for p in res if p["pinned"]["crash"] and p["before"]["crash"]
                and not p["fix"]["crash"]]
    if a_probes:
        verdict, reason = "A", "pinned and before-fix crash, fix does not"
    elif not probes:
        verdict, reason = "crash-other", "no probe for the crashed stage(s)"
    elif not any(p["pinned"]["crash"] for p in res):
        verdict, reason = "crash-other", "no probe crashes on pinned (unreproduced)"
    elif any(p["pinned"]["crash"] and p["fix"]["crash"] for p in res):
        verdict, reason = "crash-other", "a probe crashes on pinned and on fix"
    else:
        verdict, reason = "crash-other", "probes crashing on pinned do not crash before-fix"
    return {"key": rec["key"], "verdict": verdict, "reason": reason, "probes": res,
            "probes_total": len(probes), "probes_skipped_after_A": len(probes) - len(res)}


def cmd_replay(a) -> int:
    out = Path(a.out)
    done = {r["key"] for r in read_jsonl(out / "replay.jsonl")}
    todo = [r for r in read_jsonl(out / "evals.jsonl")
            if (r.get("a_rule") or {}).get("verdict") == "pending" and r["key"] not in done]
    print(f"replay: {len(todo)} crashed pairs to replay", flush=True)
    if not todo:
        write_atomic(out / "pending-replay.txt", "0\n")
        return 0
    for lab in ("pinned", "before", "fix"):
        pg.ensure_work_db(lab)
    targets = {lab: HostTarget(lab) for lab in ("pinned", "before", "fix")}
    with open_append(out / "replay.jsonl") as fh:
        for i, rec in enumerate(todo, 1):
            if stopped(out):
                return EXIT_STOPPED
            r = replay_one(rec, targets)
            fh.write(jdump(r) + "\n")
            fh.flush()
            print(f"[{i}/{len(todo)}] {rec['key']}: {r['verdict']} ({r['reason']})", flush=True)
    write_atomic(out / "pending-replay.txt", "0\n")
    return 0


# --- report --------------------------------------------------------------------------------------

COLS = ["run", "seed", "table", "id_a", "id_b", "cached", "has_empty", "all_int",
        "n_violations", "n_viol_R1_R4", "n_viol_R5_R12", "crash", "a_verdict", "b_verdict",
        "error", "n_counted_R1_R4", "n_counted_R5_R12", "crash_functions", "valid_a",
        "valid_b", "key"]


def cmd_report(a) -> int:
    out = Path(a.out)
    evals = {r["key"]: r for r in read_jsonl(out / "evals.jsonl")}
    replays = {r["key"]: r for r in read_jsonl(out / "replay.jsonl")}
    seeds = [json.loads(p.read_text(encoding="utf-8"))
             for p in sorted((out / "seeds").glob("*.json"))]
    c = Counter()
    keys_a, keys_b = set(), set()
    seed_secs = eval_secs = 0.0
    excl = Counter()
    with (out / "pairs.csv").open("w", newline="", encoding="utf-8") as fc, \
            (out / "violations.jsonl").open("w", encoding="utf-8") as fv:
        w = csv.DictWriter(fc, COLS)
        w.writeheader()
        for s in seeds:
            seed_secs += s["seconds"]
            for t, e in (s.get("excluded") or {}).items():
                for k2, v in e.items():
                    excl[k2] += v
            for row in s["rows"]:
                rec = evals.get(row.get("key")) if row.get("key") else None
                out_row = {"run": s["run"], "seed": s["seed"], "table": row["table"],
                           "id_a": row["id_a"], "id_b": row["id_b"],
                           "cached": int(bool(row["cached"])), "valid_a": row.get("valid_a"),
                           "valid_b": row.get("valid_b"), "key": row.get("key"),
                           "error": row.get("error")}
                c["pair_rows"] += 1
                c["cache_hits"] += bool(row["cached"])
                if rec is None:
                    c["rows_error"] += 1
                    w.writerow(out_row)
                    continue
                vs = rec["violations"]
                pred = [v for v in vs if v["rule"] in PREDICATE_RULES]
                ovl = [v for v in vs if v["rule"] not in PREDICATE_RULES]
                av = (rec.get("a_rule") or {}).get("verdict", "")
                if av == "pending" and rec["key"] in replays:
                    av = replays[rec["key"]]["verdict"]
                bv = rec["b_rule"]["verdict"]
                out_row.update(
                    has_empty=rec["has_empty"], all_int=rec["all_int"], n_violations=len(vs),
                    n_viol_R1_R4=len(pred), n_viol_R5_R12=len(ovl),
                    n_counted_R1_R4=sum(v["counted"] for v in pred),
                    n_counted_R5_R12=sum(v["counted"] for v in ovl),
                    crash=int(rec["crash"]["crash"]),
                    crash_functions=";".join(rec["crash"]["functions"]),
                    a_verdict=av, b_verdict=bv,
                    error=rec["error"] or row.get("error"))
                w.writerow(out_row)
                c["rows_error"] += bool(rec["error"])
                c["has_empty"] += bool(rec["has_empty"])
                c["all_int"] += bool(rec["all_int"])
                c["any_R1_R4"] += bool(pred)
                c["any_R5_R12"] += bool(ovl)
                c["counted_R1_R4"] += any(v["counted"] for v in pred)
                c["counted_R5_R12"] += any(v["counted"] for v in ovl)
                c["crash"] += bool(rec["crash"]["crash"])
                c[f"a_{av or 'none'}"] += 1
                c[f"b_{bv or 'none'}"] += 1
                if av == "A":
                    keys_a.add(rec["key"])
                if bv == "B":
                    keys_b.add(rec["key"])
                for v in vs:
                    fv.write(jdump({"run": s["run"], "seed": s["seed"], "table": row["table"],
                                    "id_a": row["id_a"], "id_b": row["id_b"],
                                    "cached": bool(row["cached"]), "key": rec["key"],
                                    "rule": v["rule"], "sub": v["sub"],
                                    "function": v["function"], "orientation": v["orientation"],
                                    "paths": v["paths"], "tier": v["tier"], "band": v["band"],
                                    "counted": v["counted"], "raw": v["raw"]}) + "\n")
    for r in evals.values():
        eval_secs += r.get("seconds") or 0.0
    n_new = sum(s["evaluated"] for s in seeds)
    summary = {
        "note": "orientation ab = (row id_a, row id_b); B and A verdicts are pair-level parts "
                "of the matching rules; R1-R4 = predicate properties, R5-R12 = overlay "
                "properties (R12f, R12g); 'counted' = X's analysis.counted",
        "seeds": len(seeds), "pair_rows": c["pair_rows"],
        "excluded": dict(excl),
        "unique_pairs_evaluated": len(evals), "cache_hits": c["cache_hits"],
        "rows": {k: v for k, v in sorted(c.items())},
        "pairs_A": c["a_A"], "distinct_A": len(keys_a),
        "pairs_B": c["b_B"], "distinct_B": len(keys_b),
        "pending_replay": sum(1 for r in evals.values()
                              if (r.get("a_rule") or {}).get("verdict") == "pending"
                              and r["key"] not in replays),
        "throughput": {
            "seed_wall_seconds": round(seed_secs, 2),
            "pair_rows_per_s": round(c["pair_rows"] / seed_secs, 3) if seed_secs else None,
            "eval_seconds": round(eval_secs, 2),
            "evaluated_pairs_in_these_seeds": n_new,
            "evaluated_pairs_per_s": round(len(evals) / eval_secs, 3) if eval_secs else None,
        },
    }
    write_atomic(out / "summary.json", json.dumps(summary, indent=2, default=str))
    print(json.dumps(summary, indent=2, default=str), flush=True)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="scc_pairs.pairs")
    ap.add_argument("command", choices=("eval", "replay", "report"))
    ap.add_argument("--run-root", default="/runs")
    ap.add_argument("--out", default="/out")
    ap.add_argument("--seeds", nargs="*")
    ap.add_argument("--pairs")
    ap.add_argument("--run-label", default="")
    a = ap.parse_args(argv)
    return {"eval": cmd_eval, "replay": cmd_replay, "report": cmd_report}[a.command](a)


if __name__ == "__main__":
    sys.exit(main())

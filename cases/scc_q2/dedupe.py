"""Deduplication of Q2 records into cases, and the output files (standard library only).

A per-record result (one line of records.jsonl) has:
  run, seed, record, induce, predicate, oracle, known_issue, matcher_verdict, q1_norm, q2_norm,
  status (reproduced | unreproduced | failure), stage, reason, pairs.
Each pair: a1_id, a2_id, side (query1 | query2: the query whose id rows hold the surplus),
multiplicity (the surplus), and t0_a1, t0_a2, t1_a1, t1_a2: the rows with that id in that table,
each [valid, hex EWKB of ST_Normalize(geom)] (sorted; None for a NULL geom).

Case key (deduplicated by query and normalised disagreeing rows):
  reproduced:   (q1_norm, q2_norm, sorted multiset of (side, multiplicity, t0_a1, t0_a2,
                 t1_a1, t1_a2)); ids are not part of the key.
  unreproduced: (q1_norm, q2_norm, seed): no disagreeing rows exist, so records only merge
                 within one seed (same tables, same queries).
Failures are not cases; they go to failures.csv.
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

CASE_COLS = ["case_id", "run", "status", "predicate", "oracle", "known_issue", "n_records",
             "n_seeds", "first_seed", "first_record", "member_records"]
PAIR_COLS = ["case_id", "seed", "record", "a1_id", "a2_id", "side", "multiplicity"]
FAIL_COLS = ["run", "seed", "record", "predicate", "known_issue", "matcher_verdict", "stage",
             "reason"]


def pair_encoding(p: dict) -> list:
    return [p["side"], p["multiplicity"], p["t0_a1"], p["t0_a2"], p["t1_a1"], p["t1_a2"]]


def case_key(r: dict) -> str:
    if r["status"] == "reproduced":
        rows = sorted(json.dumps(pair_encoding(p), separators=(",", ":")) for p in r["pairs"])
        key = ["reproduced", r["q1_norm"], r["q2_norm"], rows]
    else:
        key = ["unreproduced", r["q1_norm"], r["q2_norm"], r["seed"]]
    return json.dumps(key, separators=(",", ":"))


_JOIN = re.compile(r"\b(?:(?:LEFT|RIGHT|FULL)(?:\s+OUTER)?|INNER)\s+JOIN\b", re.I)


def alt_key(r: dict, ignore_join: bool) -> str:
    """Diagnostic only (summary counts; not the case key): query1/query2 put in a canonical
    order (sides flipped with them) and, optionally, the join keyword dropped. Spatter's WHERE
    requires a1.valid and a2.valid, so its outer joins return the inner join's rows."""
    q1, q2 = r["q1_norm"], r["q2_norm"]
    if ignore_join:
        q1, q2 = _JOIN.sub("JOIN", q1), _JOIN.sub("JOIN", q2)
    flip = q1 > q2
    if flip:
        q1, q2 = q2, q1
    if r["status"] != "reproduced":
        return json.dumps(["unreproduced", q1, q2, r["seed"]])
    rows = []
    for p in r["pairs"]:
        e = pair_encoding(p)
        if flip:
            e[0] = {"query1": "query2", "query2": "query1"}[e[0]]
        rows.append(json.dumps(e, separators=(",", ":")))
    return json.dumps(["reproduced", q1, q2, sorted(rows)], separators=(",", ":"))


def case_id(key: str) -> str:
    return "q2-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def order(r: dict) -> tuple:
    return (r["seed"], r["induce"] if r.get("induce") is not None else 10**9, r["record"])


def joined(values) -> str:
    return ";".join(sorted({str(v) for v in values if v not in (None, "")}))


def build(records: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """Returns (cases, case pairs, failures)."""
    groups: dict[str, list[dict]] = defaultdict(list)
    failures = []
    for r in sorted(records, key=order):
        if r["status"] == "failure":
            failures.append({c: r.get(c, "") for c in FAIL_COLS})
        else:
            groups[case_key(r)].append(r)
    cases, pairs = [], []
    for key, members in sorted(groups.items(), key=lambda kv: order(kv[1][0])):
        cid, first = case_id(key), members[0]
        cases.append({
            "case_id": cid, "run": joined(m["run"] for m in members), "status": first["status"],
            "predicate": first["predicate"], "oracle": joined(m["oracle"] for m in members),
            "known_issue": joined(m["known_issue"] for m in members),
            "n_records": len(members), "n_seeds": len({m["seed"] for m in members}),
            "first_seed": first["seed"], "first_record": first["record"],
            "member_records": ";".join(f"{m['seed']}/{m['record']}" for m in members)})
        for p in first.get("pairs") or []:
            pairs.append({"case_id": cid, "seed": first["seed"], "record": first["record"],
                          "a1_id": p["a1_id"], "a2_id": p["a2_id"], "side": p["side"],
                          "multiplicity": p["multiplicity"]})
    return cases, pairs, failures


def write_csv(path: Path, cols: list[str], rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


def write_outputs(out: Path, records: list[dict], extra: dict) -> dict:
    cases, pairs, failures = build(records)
    write_csv(out / "cases.csv", CASE_COLS, cases)
    write_csv(out / "case-pairs.csv", PAIR_COLS, pairs)
    write_csv(out / "failures.csv", FAIL_COLS, failures)

    def pk(r):
        return f"{r['predicate']}|{r['known_issue'] or '-'}"

    status = Counter(r["status"] for r in records)
    summary = {
        **extra,
        "records": len(records),
        "reproduced": status.get("reproduced", 0),
        "unreproduced": status.get("unreproduced", 0),
        "failures": status.get("failure", 0),
        "failures_by_stage": dict(Counter(r["stage"] for r in records
                                          if r["status"] == "failure")),
        "unreproduced_by_reason": dict(Counter(r["reason"].split(" (")[0] for r in records
                                               if r["status"] == "unreproduced")),
        "cases": len(cases),
        "cases_reproduced": sum(c["status"] == "reproduced" for c in cases),
        "cases_unreproduced": sum(c["status"] == "unreproduced" for c in cases),
        "before_dedupe_by_predicate_known_issue": dict(sorted(Counter(
            pk(r) for r in records).items())),
        "before_dedupe_reproduced_by_predicate_known_issue": dict(sorted(Counter(
            pk(r) for r in records if r["status"] == "reproduced").items())),
        "after_dedupe_by_predicate_known_issue": dict(sorted(Counter(
            f"{c['predicate']}|{c['known_issue'] or '-'}" for c in cases).items())),
        "after_dedupe_reproduced_by_predicate_known_issue": dict(sorted(Counter(
            f"{c['predicate']}|{c['known_issue'] or '-'}" for c in cases
            if c["status"] == "reproduced").items())),
        "diagnostic_cases_if_query_order_canonical": len({
            alt_key(r, False) for r in records if r["status"] != "failure"}),
        "diagnostic_cases_if_query_order_canonical_and_join_ignored": len({
            alt_key(r, True) for r in records if r["status"] != "failure"}),
        "counts_equal_spatter_log":dict(Counter(str(r.get("counts_equal_spatter"))
                                                 for r in records)),
        "case_key": "reproduced: normalised query1, query2 + multiset of (side, multiplicity, "
                    "ST_Normalize hex EWKB of a1 and a2 in t0 and t1); unreproduced: "
                    "normalised query1, query2 + seed",
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary

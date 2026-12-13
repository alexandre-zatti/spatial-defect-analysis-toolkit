"""Unit checks: the COUNT(*) rewrite over Spatter's query shapes, and the case key.

usage (no database needed): python -m scc_q2.unit_q2
"""
from __future__ import annotations

import sys

from . import dedupe
from .extract import rewrite, spatter_count

Q = ("SELECT COUNT(*)         FROM {t} As a1          {j} {t} As a2 ON {p}          "
     "WHERE  a1.valid = True and a2.valid = True and a1.id <> a2.id;")
PREDS = ["ST_Within(a1.geom, a2.geom)", "ST_DFullyWithin(a1.geom, a2.geom, 7)",
         "ST_NDDFullyWithin(a1.geom, a2.geom, 12)", "ST_LineCrossingDirection(a1.geom, a2.geom) > -1",
         "ST_LineCrossingDirection(a1.geom, a2.geom) > 0", "ST_OrderingEquals(a1.geom, a2.geom)"]
JOINS = ["JOIN", "LEFT OUTER JOIN", "RIGHT OUTER JOIN"]


def main() -> int:
    bad = 0

    def check(cond, msg):
        nonlocal bad
        if not cond:
            bad += 1
            print("FAIL", msg)

    for t in ("t0", "t1"):
        for j in JOINS:
            for p in PREDS:
                q = Q.format(t=t, j=j, p=p)
                r = rewrite(q)
                check(r == q.replace("COUNT(*)", "a1.id, a2.id") and "COUNT" not in r, q)
    for q in ["SELECT COUNT(*) FROM t0 As a1 JOIN t0 As a2 ON ST_Within(a1.geom, a2.geom) "
              "WHERE a1.id IN (SELECT COUNT(*) FROM t0);",
              "SELECT COUNT(DISTINCT a1.id) FROM t0 As a1 JOIN t0 As a2 ON true WHERE true;",
              "SELECT COUNT(*) FROM t0 As a1, t0 As a2 WHERE ST_Within(a1.geom, a2.geom);"]:
        try:
            rewrite(q)
            check(False, f"accepted {q}")
        except ValueError:
            pass
    check(spatter_count("[(5,)]") == 5 and spatter_count("x") is None, "spatter_count")

    def rec(seed, record, status, pairs, q1="Q1", q2="Q2"):
        return {"run": "r", "seed": seed, "record": record, "induce": int(record), "status":
                status, "stage": "", "reason": "", "predicate": "Within", "oracle": "o",
                "known_issue": "unknown", "matcher_verdict": "Q2", "q1_norm": q1, "q2_norm": q2,
                "pairs": pairs}

    def pair(a, b, side="query1", n=1, g="AA"):
        return {"a1_id": a, "a2_id": b, "side": side, "multiplicity": n,
                "t0_a1": [[True, g]], "t0_a2": [[True, "BB"]], "t1_a1": [[True, g]],
                "t1_a2": [[True, "BB"]]}

    recs = [rec("s1", "0", "reproduced", [pair(6, 2)]),
            rec("s2", "1", "reproduced", [pair(9, 3)]),            # same rows, other ids: merge
            rec("s1", "2", "reproduced", [pair(6, 2, n=2)]),       # other multiplicity
            rec("s1", "3", "reproduced", [pair(6, 2, side="query2")]),
            rec("s1", "4", "reproduced", [pair(6, 2, g="CC")]),    # other geometry
            rec("s1", "5", "reproduced", [pair(6, 2)], q1="Q1b"),  # other query
            rec("s1", "6", "unreproduced", []), rec("s2", "7", "unreproduced", []),
            rec("s1", "8", "unreproduced", []),
            rec("s1", "9", "failure", [])]
    cases, pairs, fails = dedupe.build(recs)
    check(len(cases) == 7, f"cases {len(cases)} != 7")
    check(cases[0]["n_records"] == 2 and cases[0]["member_records"] == "s1/0;s2/1",
          f"merge {cases[0]}")
    check(len(fails) == 1, "failures")
    check(sum(c["status"] == "unreproduced" for c in cases) == 2, "unreproduced by seed")
    check(len(pairs) == 5, f"pairs {len(pairs)}")
    qa = "SELECT COUNT(*) FROM t0 As a1 LEFT OUTER JOIN t0 As a2 ON P WHERE C;"
    qb = "SELECT COUNT(*) FROM t1 As a1 LEFT OUTER JOIN t1 As a2 ON P WHERE C;"
    x = rec("s", "0", "reproduced", [pair(6, 2, side="query1")], q1=qa, q2=qb)
    y = rec("s", "1", "reproduced", [pair(6, 2, side="query2")], q1=qb, q2=qa)
    z = rec("s", "2", "reproduced", [pair(6, 2, side="query1")], q1=qa.replace("LEFT OUTER ", ""),
            q2=qb.replace("LEFT OUTER ", ""))
    check(dedupe.case_key(x) != dedupe.case_key(y), "main key keeps query order")
    check(dedupe.alt_key(x, False) == dedupe.alt_key(y, False), "canonical order merges mirror")
    check(dedupe.alt_key(x, False) != dedupe.alt_key(z, False), "join kept without ignore")
    check(dedupe.alt_key(x, True) == dedupe.alt_key(z, True), "join ignored merges")
    print("unit_q2:","ok" if not bad else f"{bad} failed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

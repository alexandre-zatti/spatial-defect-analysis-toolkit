"""Per-lane detection times and throughput of the finished E3 campaign (read-only on its files).

Run:  python -I e3_lane_measures.py [EXPERIMENT_DIR]
Default EXPERIMENT_DIR is $SCC_X_DIR (the experiment folder of X), else ./experiment.
Writes e3_lane_measures.csv next to this script. Opens every SQLite file with immutable=1, so
nothing in the experiment folder is written (the -wal files of E3 are empty).

Time bases (all are lane running seconds, the 23-minute stop excluded):
- wall:  clock time. Session 1 starts at runs.started (run_id 1, UTC), session 2 runs from
         runs.started to runs.finished (run_id 2). A point inside a session is the earliest
         progress.log line (local time) whose stored count `done=` is the largest <= the point's
         count, plus the `cost` of the chunks between that count and the point. runs.finished
         is NULL for session 1 (killed), so its end is the same anchored estimate at its last
         stored chunk; the uncommitted chunk lost at the kill is not counted.
- cost:  sum, in storage order, of batches.gen_seconds + campaign_pairs.wall_s + batches.seconds
         (generation, per-pair evaluate wall time, chunk index join). Code overhead between those
         timers and the lost (uncommitted) chunk at the kill are not in it.
- secjson: sum of the values of the JSON dict in pairs.seconds (per-pair, per-stage SQL timings
         plus `batch_lane_share` = batches.seconds / n_pairs). Not cumulative and not wall time.
A detection is timed at the commit of the chunk (25 indices x 4 arms) holding the detecting pair.
Stand-ins: family A = first pair with an outcomes row of kind 'crash'; family B = first pair with
an R3 violation where 'EMPTY' occurs in pairs.a or pairs.b (raw campaign pair, not shrunk).
Finding counts use runs/e3/triage/findings.json with the rule of tavs/families.py, attributed to
the lane of each finding's representative (rep_item.lane).
"""
import csv
import json
import sqlite3
import os
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

DEFAULT_X = Path(os.environ.get("SCC_X_DIR", "experiment"))
OUT = Path(__file__).resolve().parent / "e3_lane_measures.csv"
DOC = {"pairs": 640_000, "A": 254, "B": 58}


def family(f):  # same rule as tavs/families.py for crash and R3
    if f["rule"] == "crash":
        return "A"
    if f["rule"] == "R3":
        return "B" if "EMPTY" in f["a"] + f["b"] else "C"
    return None


def ts(s):
    return datetime.fromisoformat(s)


def read_progress(path):
    """lane -> list of (local datetime, done); 'start' lines separate sessions."""
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        p = line.split()
        if len(p) < 4 or not p[2].startswith("lane"):
            continue
        done = next(int(x[5:]) for x in p if x.startswith("done="))
        out.setdefault(p[2], []).append((datetime.fromisoformat(p[0] + " " + p[1]), done))
    return out


def lane_measures(x, lane, progress, findings_by_lane):
    f = x / "runs" / "e3" / f"lane{lane}.sqlite"
    db = sqlite3.connect(f.as_uri() + "?immutable=1", uri=True)
    runs = db.execute("SELECT run_id, started, finished, params FROM runs ORDER BY run_id").fetchall()
    assert len(runs) == 2, runs
    seeds = json.loads(runs[0][3])["seeds"]
    pairs = db.execute(
        "SELECT p.pair_id, p.run_id, c.seed, c.kind, c.idx, c.arm, c.wall_s, p.seconds, "
        "instr(p.a, 'EMPTY') + instr(p.b, 'EMPTY') > 0 FROM pairs p JOIN campaign_pairs c "
        "USING (pair_id) ORDER BY p.pair_id").fetchall()
    batches = db.execute("SELECT batch_id, run_id, seed, kind, idx_from, idx_to, n_pairs, "
                         "seconds, gen_seconds FROM batches ORDER BY batch_id").fetchall()
    crash = Counter(r[0] for r in db.execute("SELECT pair_id FROM outcomes WHERE kind='crash'"))
    r3 = {r[0] for r in db.execute("SELECT DISTINCT pair_id FROM violations WHERE rule='R3'")}
    db.close()

    # chunk boundaries: batches in batch_id order cover pairs in pair_id order
    pos = 0
    chunk_end = {}            # pair_id -> (stored count at the chunk's commit, cost, secjson)
    cost = secjson = 0.0
    for (bid, run_id, seed, kind, i0, i1, n, bsec, gsec) in batches:
        chunk = pairs[pos:pos + n]
        assert len(chunk) == n and all(p[1] == run_id and p[2] == seed and p[3] == kind
                                       and i0 <= p[4] <= i1 for p in chunk), (lane, bid)
        cost += gsec + bsec + sum(p[6] for p in chunk)
        secjson += sum(sum(json.loads(p[7]).values()) for p in chunk)
        pos += n
        for p in chunk:
            chunk_end[p[0]] = (pos, cost, secjson)
    assert pos == len(pairs), (lane, pos, len(pairs))
    n_s1 = sum(1 for p in pairs if p[1] == runs[0][0])

    # wall clock: progress.log is local time, runs.* is UTC; offset from the session-1 start line
    pts = progress[f"lane{lane}"]
    split = next(i for i, (t, d) in enumerate(pts) if i > 0 and d < pts[i - 1][1] or
                 (i > 0 and (t - pts[i - 1][0]) > timedelta(minutes=10)))
    s1, s2 = pts[:split], pts[split:]
    off = timedelta(hours=round((s1[0][0] - ts(runs[0][1]).replace(tzinfo=None))
                                .total_seconds() / 3600))
    start1 = ts(runs[0][1]).replace(tzinfo=None) + off
    start2 = ts(runs[1][1]).replace(tzinfo=None) + off
    end2 = ts(runs[1][2]).replace(tzinfo=None) + off
    assert s2[0][1] == n_s1 and s2[-1][1] == len(pairs), lane
    assert abs((s2[-1][0] - end2).total_seconds()) <= 2, (lane, s2[-1][0], end2)
    assert abs((s1[0][0] - start1).total_seconds()) <= 2, (lane, s1[0][0], start1)
    cost_at = {0: 0.0}
    cost_at.update({v[0]: v[1] for v in chunk_end.values()})

    def anchored(points, start, k):
        """progress lines log the stored count right after a chunk commit (every 200 pairs) or
        while a chunk runs (every 60 s); take the earliest line with the largest count <= k and
        add the DB-recorded cost of the chunks from there to k."""
        d0 = max(d for _, d in points if d <= k)
        t0 = min(t for t, d in points if d == d0)
        return (t0 - start).total_seconds() + cost_at[k] - cost_at[d0]

    dur1 = anchored(s1, start1, n_s1)
    wall_total = dur1 + (end2 - start2).total_seconds()

    def wall_at(k):
        if k <= n_s1:
            return anchored(s1, start1, k)
        return dur1 + anchored(s2, start2, k)

    def first(pred):
        for p in pairs:
            if pred(p):
                k, c, sj = chunk_end[p[0]]
                return {"pair_id": p[0], "pair": f"{p[2]}/{p[3]}/{p[4]}/{p[5]}",
                        "session": 1 if p[1] == runs[0][0] else 2, "chunk_commit_count": k,
                        "wall_s": round(wall_at(k), 1), "cost_s": round(c, 1),
                        "secjson_s": round(sj, 1)}
        return None

    a = first(lambda p: p[0] in crash)
    b = first(lambda p: p[0] in r3 and p[8])
    cost_total, sj_total = chunk_end[pairs[-1][0]][1:]
    row = {"lane": f"lane{lane}", "seeds": " ".join(map(str, seeds)), "pairs_tested": len(pairs),
           "pairs_session1": n_s1,
           "wall_running_s": round(wall_total, 1), "cost_running_s": round(cost_total, 1),
           "secjson_total_s": round(sj_total, 1),
           "pairs_per_h_wall": round(3600 * len(pairs) / wall_total),
           "pairs_per_h_cost": round(3600 * len(pairs) / cost_total)}
    for tag, d in (("A", a), ("B", b)):
        for k in ("wall_s", "cost_s", "secjson_s", "pair_id", "pair", "session",
                  "chunk_commit_count"):
            row[f"first{tag}_{k}"] = d[k] if d else ""
    row.update({"A_crash_pairs_raw": len(crash), "A_crash_events_raw": sum(crash.values()),
                "A_findings": findings_by_lane["A"][f"lane{lane}"],
                "B_r3_empty_pairs_raw": sum(1 for p in pairs if p[0] in r3 and p[8]),
                "B_findings": findings_by_lane["B"][f"lane{lane}"],
                "session1_chunks_after_last_log": (n_s1 - s1[-1][1]) // 100})
    return row


def main(argv):
    x = Path(argv[0]) if argv else DEFAULT_X
    progress = read_progress(x / "runs" / "e3" / "progress.log")
    fj = json.loads((x / "runs" / "e3" / "triage" / "findings.json").read_text(encoding="utf-8"))
    by_lane = {"A": Counter(), "B": Counter()}
    fam_total = Counter()
    for f in fj["findings"]:
        fam = family(f)
        if fam in by_lane:
            lanes = {r["item"].split(":")[0] for r in f["representatives"]}
            assert lanes == {f["rep_item"]["lane"]}, f["key_id"]
            by_lane[fam][f["rep_item"]["lane"]] += 1
            fam_total[fam] += 1
    rows = [lane_measures(x, i, progress, by_lane) for i in range(5)]
    tot = {k: "" for k in rows[0]}
    tot["lane"] = "TOTAL"
    for k in ("pairs_tested", "pairs_session1", "wall_running_s", "cost_running_s",
              "secjson_total_s", "A_crash_pairs_raw", "A_crash_events_raw", "A_findings",
              "B_r3_empty_pairs_raw", "B_findings"):
        tot[k] = round(sum(r[k] for r in rows), 1)
    rows.append(tot)
    with OUT.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {OUT}")
    for r in rows:
        print(r)
    print("check pairs", tot["pairs_tested"], "doc", DOC["pairs"],
          "| A findings", tot["A_findings"], "doc", DOC["A"], "(families.py total", fam_total["A"], ")",
          "| B findings", tot["B_findings"], "doc", DOC["B"], "(total", fam_total["B"], ")")
    print("lane-hours wall", round(tot["wall_running_s"] / 3600, 2),
          "cost", round(tot["cost_running_s"] / 3600, 2),
          "| mean lane minutes wall", round(tot["wall_running_s"] / 300, 1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

"""Merge lane outputs of scc_q2.extract and deduplicate across lanes (standard library only).

usage: python -m scc_q2.merge --in /data --out /data/merged [--require-done]

Reads every <in>/*/records.jsonl (one per lane folder), re-applies the same case key over
all of them, and writes cases.csv, case-pairs.csv, failures.csv, summary.json in --out.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import dedupe


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--require-done", action="store_true",
                    help="refuse unless every lane folder has DONE holding 0")
    args = ap.parse_args(argv)
    inp, out = Path(args.inp), Path(args.out)
    lanes = sorted(p.parent for p in inp.glob("*/records.jsonl") if p.parent != out)
    done = {}
    for d in lanes:
        f = d / "DONE"
        done[d.name] = f.read_text(encoding="utf-8-sig").strip() if f.exists() else None
    if args.require_done and any(v != "0" for v in done.values()):
        print(f"lanes not finished cleanly: {done}", file=sys.stderr)
        return 2
    records, lane_summaries = [], {}
    for d in lanes:
        with (d / "records.jsonl").open(encoding="utf-8") as fh:
            records += [json.loads(ln) for ln in fh if ln.strip()]
        s = d / "summary.json"
        if s.exists():
            j = json.loads(s.read_text(encoding="utf-8"))
            lane_summaries[d.name] = {k: j.get(k) for k in (
                "records", "reproduced", "unreproduced", "failures", "cases", "seconds",
                "records_per_second", "excluded_by_matcher_verdict", "pinned_version")}
    out.mkdir(parents=True, exist_ok=True)
    s = dedupe.write_outputs(out, records, {
        "merged_from": [str(d) for d in lanes], "lane_done": done, "lanes": lane_summaries,
        "run": ";".join(sorted({r["run"] for r in records}))})
    print(json.dumps({k: s[k] for k in ("records", "reproduced", "unreproduced", "failures",
                                        "cases")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

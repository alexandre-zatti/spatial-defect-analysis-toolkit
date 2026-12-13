"""Q2 cell 3: disagreeing row pairs of every Spatter discrepancy record (runs in a cell-2 style
runner: /match = match, /cq2 = cases on PYTHONPATH, pinned shared).

  python -I /q2/spatter_extract.py --run-root /runs --out /out --run-label q2cell3 --seeds 'lane-0/*'

The comparison's extractor (scc_q2.extract, unchanged) replays each record on the rebuilt tables
(3a counts, 3b id pairs). In the comparison it took only records with matcher verdict Q2 or
unreproduced; here every record is taken (no matcher is run: attribution uses the ledger rules),
by giving every (seed, record) the verdict "Q2". Crash records come out as failures with stage
"input" (no query pair), as in the comparison; the attribution step reads them from
records.jsonl. Outputs as scc_q2.extract (records.jsonl, cases.csv, case-pairs.csv, failures.csv,
summary.json).
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True
sys.path[:0] = ["/cq2", "/match"]  # python -I ignores PYTHONPATH
from scc_q2 import extract  # noqa: E402  (/cq2, read-only)


class AllQ2(dict):
    def get(self, key, default=None):
        return {"seed": key[0], "record": key[1], "kind": "", "verdict": "Q2",
                "known_issue": "", "reason": "q2 journal: every record taken"}

    def __len__(self):
        return 0


extract.read_matches = lambda _root: AllQ2()

if __name__ == "__main__":
    args = sys.argv[1:]
    if "--match-root" not in args:
        args += ["--match-root", "/nonexistent"]
    sys.exit(extract.main(args))

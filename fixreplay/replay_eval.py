"""Fix replay, container side: the frozen ledger rules on one PostGIS image
(driver fixreplay.py).

Runs in the scc-match-runner image, sharing the network namespace of one throwaway PostGIS
container of the image under test. All three ledger targets ("pinned", "before", "fix") are
pointed at that one server (SCC_*_HOST=127.0.0.1), so every rule step runs on the image under
test. The rules are called as Q1 reach called them (reach.py eval_input): rules.run_rule on
(a, b) and on (b, a), verdicts combined holds > rule-error > does-not-hold. Rule code is
imported unchanged from /ledger (scc_ledger); X (tavs.rules: PRIMERS) from /x.

  python -I /fixreplay/replay_eval.py --out /out --target LABEL

Reads /out/inputs.jsonl; appends one line per item to /out/raw/LABEL.jsonl (resumable: items
already there are skipped); writes /out/raw/LABEL.setup.json. A file STOP in /out stops between
items (exit 3).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
LEDGER = os.environ.get("SCC_LEDGER", "/ledger")
if LEDGER not in sys.path:
    sys.path.insert(0, LEDGER)

ORDER_RANK = {"holds": 0, "crash": 1, "rule-error": 2, "does-not-hold": 3}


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


def has_crash_kind(o) -> bool:
    """A step error of kind "crash" anywhere in a rule's evidence (db.StepError.as_dict, the
    N1 dfullywithin error, B's per-predicate errors)."""
    if isinstance(o, dict):
        if o.get("kind") == "crash":
            return True
        return any(has_crash_kind(v) for v in o.values())
    if isinstance(o, list):
        return any(has_crash_kind(v) for v in o)
    return False


def order_status(rule: str, r: dict) -> str:
    """holds | does-not-hold | crash (a rule-error caused by a server crash in a step where the
    rule does not expect one) | rule-error (any other rule error). Crash1594 expects crashes:
    its rule-errors stay rule-error."""
    v = r["verdict"]
    if v in ("holds", "does-not-hold"):
        return v
    if rule != "Crash1594" and has_crash_kind(r.get("evidence")):
        return "crash"
    return "rule-error"


def combine_status(sts: list[str]) -> str:
    return min(sts, key=lambda s: ORDER_RANK[s])


def combine_q1(vs: list[str]) -> str:
    """reach.combine, unchanged semantics."""
    if "holds" in vs:
        return "holds"
    if "rule-error" in vs:
        return "rule-error"
    return "does-not-hold"


FUNCS_SQL = r"SELECT count(*) FROM pg_proc WHERE proname LIKE 'scc\_%'"


def durable_setup(db) -> tuple[str, int]:
    """db.setup (frozen), then CHECKPOINT. The servers run with synchronous_commit=off (X's
    flags, as Q1): a backend crash shortly after setup can lose the setup's last commits (the
    smoke of 2026-12-07 lost the rules.sql functions on two images when Crash1594's first crash
    came about a second after setup). The checkpoint makes the setup durable before any rule."""
    vers = db.setup("pinned")
    with db.connect("pinned") as c:
        c.execute("CHECKPOINT")
        n = c.execute(FUNCS_SQL).fetchone()[0]
    return vers, n


def funcs_present(db, n0: int):
    r = db.call("pinned", FUNCS_SQL)
    return r["ok"] and r["value"][0] == n0, (r["value"] or [None])[0] if r["ok"] else r["error"]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--target", required=True)
    a = ap.parse_args(argv)
    out = Path(a.out)
    from scc_ledger import db, rules
    raw = out / "raw"
    raw.mkdir(exist_ok=True)
    t0 = time.time()
    vers, n_funcs = durable_setup(db)
    code = {p: hashlib.sha256((Path(LEDGER) / "scc_ledger" / p).read_bytes()).hexdigest()
            for p in ("rules.py", "db.py", "forms.py", "rules.sql", "remove_empty.sql", "sets.py")}
    xr = Path(os.environ.get("SCC_X", "/x")) / "tavs" / "rules.py"
    code["x:tavs/rules.py"] = hashlib.sha256(xr.read_bytes()).hexdigest()
    (raw / f"{a.target}.setup.json").write_text(json.dumps(
        {"target": a.target, "postgis_full_version": vers, "scc_functions": n_funcs,
         "hosts": db.HOSTS,
         "timeout_ms": db.TIMEOUT_MS, "code_sha256": code, "setup_s": round(time.time() - t0, 2),
         "time": time.strftime("%Y-%m-%dT%H:%M:%S")}, indent=1), encoding="utf-8")
    print(f"[{a.target}] setup: {vers}", flush=True)
    dest = raw / f"{a.target}.jsonl"
    done = {r["item"] for r in read_jsonl(dest)}
    items = [r for r in read_jsonl(out / "inputs.jsonl") if r["item"] not in done]
    print(f"[{a.target}] {len(done)} items done earlier, {len(items)} to evaluate", flush=True)
    t1 = time.time()
    with dest.open("a", encoding="utf-8") as fh:
        for i, it in enumerate(items, 1):
            if (out / "STOP").exists():
                print("STOP file found", flush=True)
                return 3
            cls, x, y, fmt = it["class"], it["a_text"], it["b_text"], it["fmt"]
            ts = time.perf_counter()
            # the rule functions must be present before and after the item; when they are
            # missing (lost in a crash), setup is redone and the item evaluated again (twice
            # at most); every such event is recorded
            setup_events = []
            for attempt in (1, 2, 3):
                ok, seen = funcs_present(db, n_funcs)
                if not ok:
                    setup_events.append({"attempt": attempt, "when": "before", "found": seen})
                    durable_setup(db)
                per, st = {}, {}
                for o, (p, q) in (("ab", (x, y)), ("ba", (y, x))):
                    per[o] = rules.run_rule(cls, p, q, fmt)
                    st[o] = order_status(cls, per[o])
                ok, seen = funcs_present(db, n_funcs)
                if ok:
                    break
                setup_events.append({"attempt": attempt, "when": "after", "found": seen,
                                     "discarded_status": dict(st)})
                durable_setup(db)
            rec = {"item": it["item"], "class": cls, "target": a.target,
                   "setup_events": setup_events, "functions_ok_after": ok,
                   "status": combine_status(list(st.values())),
                   "verdict_q1_combine": combine_q1([per[o]["verdict"] for o in per]),
                   "order_status": st,
                   "crash_seen": {o: has_crash_kind(per[o].get("evidence")) for o in per},
                   "orders": per, "seconds": round(time.perf_counter() - ts, 3),
                   "time": time.strftime("%Y-%m-%dT%H:%M:%S")}
            fh.write(jdump(rec) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
            print(f"[{a.target}] [{i}/{len(items)}] {it['item']} {cls}: {rec['status']} "
                  f"{st} {rec['seconds']} s", flush=True)
    print(f"[{a.target}] done: {len(items)} items in {time.time() - t1:.0f} s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

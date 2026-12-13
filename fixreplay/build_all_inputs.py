"""Input list for the fix replay on every triggering input of the classes with a fix (B, O1, N2).

Reads the Q1 reach records (journal-2026-11-09/q1/reach: per_input.jsonl streamed line by line,
texts from queue-e3.sqlite / queue-spatter.sqlite, read only) and applies the Q1 "Sees" draw's
definitions (sees/sees.py load_reach and cmd_draw, reproduced here without change):
verdicts merged over records (holds > rule-error > does-not-hold), corpora from the record rows,
the per-class result kept from a record where the class holds, the coordinate check (integer
coordinates, |coordinate| < 2^20), single-rule = no other ledger class holds, a norm_key with a
single-rule input is in the single-rule pool only.

Every distinct (class, corpus, norm_key) whose merged verdict for the class is "holds" becomes one
item, also the inputs the draw excluded and the multi-rule ones. Pool label of a norm_key:
"single" when one of its inputs is in the draw's eligible single-rule pool, else "multi" when one
is in the eligible multi-rule pool, else "excluded" (every input failed the coordinate check; the
exclusion reason and the draw pool it would have had are kept). Representative: the smallest
input_key among the inputs carrying that label; the number and keys of all holding inputs
sharing the norm_key are kept.

  build_all_inputs.py --out DIR

Writes DIR/all_inputs.jsonl (items in the fixreplay.py inputs format plus provenance fields),
DIR/all_inputs.csv (counts), DIR/reconcile.csv (against the draw's pools.csv and
exclusions.csv), DIR/draw_check.json (the drawn items of B, O1, N2 against this list),
DIR/build.json (provenance).

  build_all_inputs.py --out DIR --rest PER_KEY_JSONL

Writes instead the stored inputs that the per-key list left out: one item per (class, corpus,
input_key) whose merged verdict for the class is "holds" and that is not the representative of
its (class, corpus, norm_key) in PER_KEY_JSONL (the all_inputs.jsonl of a finished build, read
only; the representatives rebuilt here must equal it). Item id "<class>|<corpus>|<pool>|r<rank>"
(the per-key ids end in a bare number, so the two never collide); pool, norm_key fields and the
draw's sample are those of the norm_key, the Q1 result, draw pool and coordinate check are those
of the input itself; "representative_item" and "representative_input_key" name the per-key item
sharing the norm_key. Writes DIR/rest_inputs.jsonl, DIR/rest_inputs.csv (counts),
DIR/rest_reconcile.csv (per-key items + rest items against the distinct (class, corpus, input)
and (class, input) pairs that hold) and DIR/rest_build.json (provenance).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sqlite3
import os
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import quote

sys.dont_write_bytecode = True
D = Path(os.environ.get("SCC_DATA_DIR", "data"), "journal-2026-11-09", "q1")
REACH = D / "reach"
DRAW = D / "sees" / "draw"
RULES = ["A", "Crash1594", "B", "V1", "O1", "O2", "N2", "N1"]      # sees.py RULES
CLASSES = ["B", "O1", "N2"]
CORPORA = ("e3", "spatter")
COORD_LIMIT = 2 ** 20


def jdump(o) -> str:
    return json.dumps(o, default=str, ensure_ascii=False, separators=(",", ":"))


def combine(vs):
    if "holds" in vs:
        return "holds"
    if "rule-error" in vs:
        return "rule-error"
    return "does-not-hold"


def exec_id(input_key: str) -> str:
    return "i-" + hashlib.sha256(input_key.encode()).hexdigest()[:16]


def sha256_file(p) -> str:
    h = hashlib.sha256()
    with Path(p).open("rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def coord_ok(text: str, fmt: str) -> tuple[bool, str]:
    """sees.py coord_ok, unchanged."""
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


def stream(p: Path):
    with p.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    pass


def write_rest(out: Path, per_key: Path, items, keyinfo, make_item, cand, n_lines, inp, target,
               texts, t0) -> int:
    """--rest: the holding inputs of each (class, corpus, norm_key) other than the per-key
    representative of PER_KEY_JSONL."""
    pk = list(stream(per_key))
    same = [jdump(x) for x in pk] == [jdump(x) for x in items]
    if not same:
        print(f"{per_key}: differs from the per-key list rebuilt here; nothing written",
              flush=True)
        return 2
    reps = {(x["class"], x["source"], x["input_key"]) for x in pk}
    pk_ids = {x["item"] for x in pk}
    rest, rank = [], Counter()
    for (c, corpus, nk), (label, rep_item, rep_ik, cs, kinds, dr) in keyinfo.items():
        for t in sorted({t[0]: t for t in cs}.values()):
            if (c, corpus, t[0]) in reps:
                continue
            r = rank[(c, corpus, label)]
            it = make_item(c, corpus, label, f"{c}|{corpus}|{label}|r{r:03d}", r, t, nk, cs,
                           kinds, dr)
            it["representative_item"] = rep_item
            it["representative_input_key"] = rep_ik
            rest.append(it)
            rank[(c, corpus, label)] += 1
    ids = [x["item"] for x in rest]
    if len(set(ids)) != len(ids) or set(ids) & pk_ids:
        print("rest item ids collide; nothing written", flush=True)
        return 2
    with (out / "rest_inputs.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
        for it in rest:
            fh.write(jdump(it) + "\n")
    cnt = Counter((it["class"], it["source"], it["pool"]) for it in rest)
    nks = defaultdict(set)
    for it in rest:
        nks[(it["class"], it["source"], it["pool"])].add(it["norm_key"])
    with (out / "rest_inputs.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["class", "source", "pool", "items", "norm_keys"])
        for k in sorted(cnt, key=lambda k: (CLASSES.index(k[0]), k[1], k[2])):
            w.writerow([*k, cnt[k], len(nks[k])])
    # per-key items + rest items against the distinct holding (class, corpus, input) and
    # (class, input) pairs
    rec = []
    for c in CLASSES + ["all"]:
        cl = CLASSES if c == "all" else [c]
        n_pk = sum(1 for x in pk if x["class"] in cl)
        n_rest = sum(1 for x in rest if x["class"] in cl)
        cci = {(k[0], k[1], t[0]) for k, v in cand.items() if k[0] in cl
               for ts in v.values() for t in ts}
        ci = {(k[0], t[0]) for k, v in cand.items() if k[0] in cl
              for ts in v.values() for t in ts}
        listed = [(x["class"], x["source"], x["input_key"]) for x in pk + rest
                  if x["class"] in cl]
        rec.append({"class": c, "per_key_items": n_pk, "rest_items": n_rest,
                    "total": n_pk + n_rest, "class_corpus_inputs": len(cci),
                    "class_inputs": len(ci),
                    "match": (len(listed) == len(set(listed)) and set(listed) == cci
                              and len(cci) == len(ci))})
    with (out / "rest_reconcile.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rec[0]))
        w.writeheader()
        w.writerows(rec)
    prov = {"reach": str(REACH), "per_input_lines": n_lines, "inputs_read": len(inp),
            "target_inputs": len(target), "per_key_list": str(per_key),
            "per_key_sha256": sha256_file(per_key), "per_key_items": len(pk),
            "per_key_rebuilt_equal": same, "rest_items": len(rest),
            "missing_texts": sorted(x["input_key"] for x in rest
                                    if x["input_key"] not in texts),
            "code_sha256": sha256_file(__file__),
            "per_input_sha256": sha256_file(REACH / "per_input.jsonl"),
            "drawn_sha256": sha256_file(DRAW / "drawn.jsonl"),
            "python": sys.version, "seconds": round(time.time() - t0, 1),
            "when": time.strftime("%Y-%m-%dT%H:%M:%S")}
    (out / "rest_build.json").write_text(json.dumps(prov, indent=1), encoding="utf-8")
    print(jdump({k: prov[k] for k in ("target_inputs", "per_key_items", "rest_items",
                                      "seconds")}))
    for r in rec:
        print(jdump(r))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--rest", default=None, metavar="PER_KEY_JSONL",
                    help="write the inputs left out by this per-key list instead")
    a = ap.parse_args(argv)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    # pass 1: merged verdicts and corpora of every input (sees.load_reach, light fields only)
    inp, n_lines = {}, 0
    for r in stream(REACH / "per_input.jsonl"):
        n_lines += 1
        ik = r["input_key"]
        x = inp.setdefault(ik, {"norm_key": r["norm_key"], "verdicts": {}, "rows": set()})
        for k, v in (r.get("verdicts_all_records") or r["verdicts"]).items():
            x["verdicts"][k] = combine([x["verdicts"][k], v]) if k in x["verdicts"] else v
        x["rows"].update((r.get("rows") or {}).keys())
    print(f"pass 1: {n_lines} lines, {len(inp)} inputs, {time.time() - t0:.0f} s", flush=True)
    for x in inp.values():
        cs = defaultdict(set)
        for key in x["rows"]:
            corpus, grp, kind, side, wrap = key.split("|")
            if corpus in CORPORA:
                cs[corpus].add(side)
        x["corpora"] = {c: sorted(s) for c, s in cs.items()}
        del x["rows"]
    target = {ik for ik, x in inp.items()
              if x["corpora"] and any(x["verdicts"].get(c) == "holds" for c in CLASSES)}
    # pass 2: per-class results of the target inputs (first record, replaced by a record where
    # the class holds: sees.load_reach)
    results = defaultdict(dict)
    for r in stream(REACH / "per_input.jsonl"):
        ik = r["input_key"]
        if ik not in target:
            continue
        for k, v in r["results"].items():
            if k not in CLASSES:
                continue
            if k not in results[ik] or r["verdicts"].get(k) == "holds":
                results[ik][k] = v
    print(f"pass 2: {len(target)} target inputs, {time.time() - t0:.0f} s", flush=True)
    # texts: queues in the order e3, spatter; first found (sees.load_reach)
    texts = {}
    for part in ("e3", "spatter"):
        qp = REACH / f"queue-{part}.sqlite"
        q = sqlite3.connect("file:" + quote(str(qp).replace("\\", "/")) + "?mode=ro&immutable=1",
                            uri=True)
        for ik in sorted(target):
            if ik in texts:
                continue
            row = q.execute("SELECT a_text, b_text, fmt FROM inputs WHERE input_key = ? AND "
                            "a_text IS NOT NULL", (ik,)).fetchone()
            if row:
                texts[ik] = row
        q.close()
    # per (class, corpus): candidates with their draw pool and eligibility
    cand = defaultdict(lambda: defaultdict(list))   # (c, corpus) -> nk -> [(ik, pool, ok, why)]
    combo_of = {}
    for ik in sorted(target):
        x = inp[ik]
        v = x["verdicts"]
        if ik in texts:
            at, bt, fmt = texts[ik]
            oka, ra = coord_ok(at, fmt)
            okb, rb = coord_ok(bt, fmt)
            ok, why = oka and okb, (ra if not oka else rb)
        else:
            ok, why = False, "no texts in the reach queues"
        held = [c for c in RULES if v.get(c) == "holds"]
        for c in CLASSES:
            if v.get(c) != "holds":
                continue
            others = {k: s for k, s in v.items() if k != c}
            single = all(s != "holds" for s in others.values())
            combo = "+".join(sorted([c] + [k for k, s in others.items() if s == "holds"],
                                    key=RULES.index)) + "".join(
                f"+{k}:rule-error" for k in RULES if others.get(k) == "rule-error")
            combo_of[(ik, c)] = combo
            for corpus in x["corpora"]:
                cand[(c, corpus)][x["norm_key"]].append(
                    (ik, "single" if single else "multi", ok, why, held))
    drawn = {}
    for d in stream(DRAW / "drawn.jsonl"):
        if d["class"] in CLASSES:
            drawn[(d["class"], d["corpus"], d["norm_key"])] = d
    def make_item(c, corpus, label, item_id, rank, t, nk, cs, kinds, dr):
        ik, dpool, ok, why, held = t
        at, bt, fmt = texts.get(ik, (None, None, None))
        rr = results[ik].get(c) or {}
        return {
            "item": item_id, "class": c, "source": corpus,
            "pool": label, "rank": rank, "input_id": exec_id(ik), "input_key": ik,
            "norm_key": nk, "combo": combo_of[(ik, c)], "a_text": at, "b_text": bt,
            "fmt": fmt,
            "q1": {"verdict": inp[ik]["verdicts"].get(c),
                   "orders": {o: r.get("verdict") for o, r in
                              (rr.get("orders") or {}).items()},
                   "seconds": rr.get("seconds")},
            "draw_pool": dpool, "exclusion_reason": None if ok else why,
            "sides": inp[ik]["corpora"].get(corpus),
            "norm_key_inputs": len({t[0] for t in cs}),
            "norm_key_input_keys": sorted({t[0] for t in cs}),
            "norm_key_kinds": kinds,
            "sample_item": dr["item"] if dr else None,
            "sample_input_key": dr["input_key"] if dr else None}

    items, mixed, keyinfo = [], [], {}
    for c in CLASSES:
        for corpus in CORPORA:
            nks = cand.get((c, corpus), {})
            labelled = []
            for nk in sorted(nks):
                cs = nks[nk]
                elig_single = [t for t in cs if t[2] and t[1] == "single"]
                elig_multi = [t for t in cs if t[2] and t[1] == "multi"]
                if elig_single:
                    label, pick = "single", elig_single
                elif elig_multi:
                    label, pick = "multi", elig_multi
                else:
                    label, pick = "excluded", cs
                kinds = sorted({("eligible" if t[2] else "excluded") + "-" + t[1] for t in cs})
                if len(kinds) > 1:
                    mixed.append({"class": c, "corpus": corpus, "norm_key": nk, "kinds": kinds})
                labelled.append((label, nk, sorted(pick)[0], cs, kinds))
            for label in ("single", "multi", "excluded"):
                rank = 0
                for lab, nk, rep, cs, kinds in labelled:
                    if lab != label:
                        continue
                    dr = drawn.get((c, corpus, nk))
                    item_id = f"{c}|{corpus}|{label}|{rank:03d}"
                    items.append(make_item(c, corpus, label, item_id, rank, rep, nk, cs, kinds,
                                           dr))
                    keyinfo[(c, corpus, nk)] = (label, item_id, rep[0], cs, kinds, dr)
                    rank += 1
    if a.rest:
        return write_rest(out, Path(a.rest), items, keyinfo, make_item, cand, n_lines, inp,
                          target, texts, t0)
    with (out / "all_inputs.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
        for it in items:
            fh.write(jdump(it) + "\n")
    # counts
    cnt = Counter((it["class"], it["source"], it["pool"]) for it in items)
    raw_cnt = Counter()
    for it in items:
        raw_cnt[(it["class"], it["source"], it["pool"])] += it["norm_key_inputs"]
    with (out / "all_inputs.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["class", "source", "pool", "items_norm_keys", "inputs_sharing"])
        for k in sorted(cnt, key=lambda k: (CLASSES.index(k[0]), k[1], k[2])):
            w.writerow([*k, cnt[k], raw_cnt[k]])
    # reconciliation against the draw's tables (per class, corpus, draw pool)
    pools = {(r["class"], r["corpus"], r["pool"]): r
             for r in csv.DictReader((DRAW / "pools.csv").open(encoding="utf-8"))}
    excl = Counter()
    for r in csv.DictReader((DRAW / "exclusions.csv").open(encoding="utf-8")):
        excl[(r["class"], r["corpus"], r["pool"])] += int(r["inputs"])
    mine_nk, mine_in, mine_ex, mine_ex_nk = Counter(), Counter(), Counter(), Counter()
    for (c, corpus), nks in cand.items():
        single_nk = {nk for nk, cs in nks.items() if any(t[2] and t[1] == "single" for t in cs)}
        for nk, cs in nks.items():
            for pool in ("single", "multi"):
                el = {t[0] for t in cs if t[2] and t[1] == pool}
                ex = [t for t in cs if not t[2] and t[1] == pool]
                mine_ex[(c, corpus, pool)] += len(ex)
                if el and not (pool == "multi" and nk in single_nk):
                    mine_nk[(c, corpus, pool)] += 1
                    mine_in[(c, corpus, pool)] += len(el)
                if ex and not el:
                    mine_ex_nk[(c, corpus, pool)] += 1
    rec = []
    for c in CLASSES:
        for corpus in CORPORA:
            for pool in ("single", "multi"):
                k = (c, corpus, pool)
                p = pools.get(k, {})
                row = {"class": c, "corpus": corpus, "pool": pool,
                       "draw_norm_keys": p.get("norm_keys"), "mine_norm_keys": mine_nk[k],
                       "draw_inputs": p.get("inputs"), "mine_inputs": mine_in[k],
                       "draw_excluded_inputs": excl[k], "mine_excluded_inputs": mine_ex[k],
                       "draw_excluded_nk_wo_eligible":
                           p.get("excluded_norm_keys_without_eligible_input"),
                       "mine_excluded_nk_wo_eligible": mine_ex_nk[k]}
                row["match"] = (str(row["draw_norm_keys"]) == str(row["mine_norm_keys"])
                                and str(row["draw_inputs"]) == str(row["mine_inputs"])
                                and row["draw_excluded_inputs"] == row["mine_excluded_inputs"]
                                and str(row["draw_excluded_nk_wo_eligible"])
                                == str(row["mine_excluded_nk_wo_eligible"]))
                rec.append(row)
    with (out / "reconcile.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rec[0]))
        w.writeheader()
        w.writerows(rec)
    # the drawn items of B, O1, N2 against this list
    by = {(it["class"], it["source"], it["norm_key"]): it for it in items}
    chk = []
    for (c, corpus, nk), d in sorted(drawn.items()):
        it = by.get((c, corpus, nk))
        dq = {o: r.get("verdict") for o, r in ((d.get("rule_result") or {}).get("orders")
                                                 or {}).items()}
        problems = []
        if it is None:
            problems.append("norm_key not in the list")
        else:
            if it["pool"] != d["pool"]:
                problems.append(f"pool {it['pool']} != drawn {d['pool']}")
            if d["input_key"] not in it["norm_key_input_keys"]:
                problems.append("drawn input_key not among the sharing inputs")
            if it["q1"]["verdict"] != d["verdicts"].get(c):
                problems.append("verdict differs")
            if it["input_key"] == d["input_key"] and (it["q1"]["orders"] != dq or (
                    it["a_text"], it["b_text"], it["fmt"]) != (d["a_text"], d["b_text"], d["fmt"])):
                problems.append("same input, orders or texts differ")
        chk.append({"sample_item": d["item"], "item": it["item"] if it else None,
                    "same_representative": bool(it) and it["input_key"] == d["input_key"],
                    "problems": problems})
    (out / "draw_check.json").write_text(json.dumps(
        {"drawn_items": len(chk), "with_problems": sum(1 for x in chk if x["problems"]),
         "same_representative": sum(1 for x in chk if x["same_representative"]),
         "items": chk}, indent=1), encoding="utf-8")
    prov = {"reach": str(REACH), "per_input_lines": n_lines, "inputs_read": len(inp),
            "target_inputs": len(target), "items": len(items),
            "missing_texts": sorted(ik for ik in target if ik not in texts),
            "norm_keys_with_mixed_kinds": mixed,
            "code_sha256": sha256_file(__file__),
            "per_input_sha256": sha256_file(REACH / "per_input.jsonl"),
            "drawn_sha256": sha256_file(DRAW / "drawn.jsonl"),
            "python": sys.version, "seconds": round(time.time() - t0, 1),
            "when": time.strftime("%Y-%m-%dT%H:%M:%S")}
    (out / "build.json").write_text(json.dumps(prov, indent=1), encoding="utf-8")
    print(jdump({k: prov[k] for k in ("inputs_read", "target_inputs", "items", "seconds")}))
    for r in rec:
        print(jdump(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())

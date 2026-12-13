"""Q1 reach scan: which defect classes the inputs of a testing tool reach. Reach only: no oracle runs here.

Host commands (Python of X/.venv, no database):
  plan-spatter  --out O [--sample n]   queue-spatter.sqlite: rows (swept Spatter pairs, t0 source,
                                       t1 follow-up), filters, stored O1 transposes, distinct inputs
  plan-known    --out O [--per n]      queue-known.sqlite from validation/inputs/known.jsonl (slice)
  plan-e3-pre   --out O [--sample n]   prep inputs: E3 pair sample (slice) and the O1 check sample
  plan-e3       --out O                queue-e3.sqlite from e3.sqlite, the stored R2 transposes and
                                       prep/ (wraps, computed transposes)
  report        --out O                reach.csv, multi_rule.csv, per_input.jsonl, report.json
Container commands (runner image, servers of one lane):
  prep          --out /out             ST_ForceCollection of every E3 geometry on pinned, features
                                       of the wrapped geometries, ST_Relate both orders for the
                                       pairs whose O1 filter is computed, and the O1 check sample
  run           --out /out --part P --shard s/K   rules on the distinct inputs of queue-P.sqlite

Filters: A, Crash1594, B, V1: either geometry is empty or has an empty member at any depth;
N2: either geometry is a GeometryCollection whose only member is a collection (top level);
N1: either geometry holds a closed non-simple LineString; O2: in one order the first has a
non-empty LineString part and the second is a collection with non-empty point and LineString
parts; O1: M(a,b) != transpose(M(b,a)) (stored or computed). Features come from
features.sqlite (corpus/common.py `features`) and, for wrapped geometries, from the
same function. Inputs are deduplicated by the exact unordered pair of geometry keys
("lo:hi"); the normalised unordered key is the sorted pair of norm_keys ("lo:hi").
Rule A runs in bare mode only (rules.rule_a(x, y, False, cache)), both orders, a fresh cache per
order; the other rules through rules.run_rule, both orders; verdicts combine as validate.combine.
A file STOP in --out stops between inputs (exit 3).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import quote

sys.dont_write_bytecode = True
IN_CONTAINER = Path("/ledger/scc_ledger").exists()
if IN_CONTAINER:
    CORPUS_CODE, CDATA, XDIR = "/corpus", Path("/cdata"), Path("/x")
    DD = None
else:
    _P = str(Path(__file__).resolve().parents[1])
    CORPUS_CODE = _P + "/corpus"
    DD = Path(os.environ.get("SCC_DATA_DIR", "data"))
    CDATA = DD / "journal-2026-11-09" / "q1" / "corpus"
    XDIR = Path(os.environ.get("SCC_X_DIR", "experiment"))
sys.path.insert(0, CORPUS_CODE)
from common import features, key_of_wkb, to_wkb  # noqa: E402  (corpus code, frozen)

import shapely  # noqa: E402

RULES = ["A", "Crash1594", "B", "V1", "O1", "O2", "N2", "N1"]
FILTER_OF = {"A": "emp", "Crash1594": "emp", "B": "emp", "V1": "emp", "O1": "o1", "O2": "o2",
             "N2": "n2", "N1": "n1"}
COLL = ("MultiPoint", "MultiLineString", "MultiPolygon", "GeometryCollection")
SEED = 20261109
BITS_SQL = ("((is_empty OR has_empty_member) | ((gtype = 'GeometryCollection' AND "
            "single_coll_member_top) << 1) | ((closed_nonsimple_line = 1) << 2) | "
            "((has_line = 1) << 3) | ((gtype IN ('MultiPoint','MultiLineString','MultiPolygon',"
            "'GeometryCollection') AND has_point AND has_line) << 4))")
ROWS_SCHEMA = """
CREATE TABLE rows (row_id INTEGER PRIMARY KEY, corpus TEXT, grp TEXT, kind TEXT, side TEXT,
  wrap TEXT, ref TEXT, key_a TEXT, key_b TEXT, input_key TEXT, norm_key TEXT,
  f_emp INTEGER, f_n2 INTEGER, f_n1 INTEGER, f_o2 INTEGER, f_o1 INTEGER, o1_src TEXT);
CREATE TABLE inputs (idx INTEGER PRIMARY KEY, input_key TEXT UNIQUE, key_a TEXT, key_b TEXT,
  norm_key TEXT, a_text TEXT, b_text TEXT, fmt TEXT, rules TEXT, o1_compute INTEGER DEFAULT 0,
  reuse TEXT, expect TEXT, n_rows INTEGER);
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
"""


# --- small helpers -------------------------------------------------------------------------------

def ro(path: Path):
    return sqlite3.connect("file:" + quote(str(path).replace("\\", "/")) + "?mode=ro&immutable=1",
                           uri=True)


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


def tr(m: str) -> str:
    return m[0] + m[3] + m[6] + m[1] + m[4] + m[7] + m[2] + m[5] + m[8]


def ukey(k1: str, k2: str) -> str:
    lo, hi = sorted((k1, k2))
    return f"{lo}:{hi}"


def bits_of(f: dict) -> int:
    return (int(bool(f["is_empty"] or f["has_empty_member"]))
            | int(f["gtype"] == "GeometryCollection" and bool(f["single_coll_member_top"])) << 1
            | int(bool(f["closed_nonsimple_line"])) << 2
            | int(bool(f["has_line"])) << 3
            | int(f["gtype"] in COLL and bool(f["has_point"]) and bool(f["has_line"])) << 4)


def pair_filters(ba: int, bb: int) -> dict:
    u = ba | bb
    return {"emp": int(bool(u & 1)), "n2": int(bool(u & 2)), "n1": int(bool(u & 4)),
            "o2": int(bool((ba & 8 and bb & 16) or (bb & 8 and ba & 16)))}


def rules_for(f: dict) -> list[str]:
    return [r for r in RULES if f.get(FILTER_OF[r])]


def geom_key(g) -> str:
    return key_of_wkb(to_wkb(g))


def code_hashes() -> dict:
    here = Path(__file__).resolve().parent
    ledger = (Path("/ledger") if IN_CONTAINER else
              Path(_P) / "ledger")
    out = {}
    for p in [ledger / "SHA256SUMS", ledger / "scc_ledger" / "rules.py", here / "reach.py"]:
        if p.exists():
            out[str(p.name if p.name != "SHA256SUMS" else "ledger/SHA256SUMS")] = \
                hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def new_queue(path: Path):
    if path.exists():
        path.unlink()
    # URI connection, so that ATTACH 'file:...?mode=ro&immutable=1' is read as a URI
    q = sqlite3.connect("file:" + quote(str(path).replace("\\", "/")), uri=True)
    q.executescript(ROWS_SCHEMA)
    return q


def build_inputs(q, texts_of, extra: dict | None = None) -> dict:
    """Distinct inputs from the rows table: filters OR-ed over the input's rows; texts of the
    representative (first) row; only inputs with a rule get texts."""
    c = Counter()
    cur = q.execute("SELECT input_key, min(row_id), max(f_emp), max(f_n2), max(f_n1), "
                    "max(f_o2), max(f_o1), count(*) FROM rows GROUP BY input_key ORDER BY "
                    "min(row_id)")
    batch = []
    for ik, rid, e, n2, n1, o2, o1, n in cur.fetchall():
        f = {"emp": e, "n2": n2, "n1": n1, "o2": o2, "o1": o1}
        rs = rules_for(f)
        c["inputs"] += 1
        c["inputs_with_rule"] += bool(rs)
        for r in rs:
            c[f"queue_{r}"] += 1
        batch.append((ik, rid, ",".join(rs), n))
    q.execute("CREATE TABLE rep (input_key TEXT PRIMARY KEY, row_id INTEGER, rules TEXT, n INTEGER)")
    q.executemany("INSERT INTO rep VALUES (?,?,?,?)", batch)
    q.commit()
    rows = q.execute("SELECT p.input_key, p.rules, p.n, r.row_id, r.key_a, r.key_b, r.norm_key, "
                     "r.ref, r.wrap FROM rep p JOIN rows r ON r.row_id = p.row_id "
                     "ORDER BY p.row_id").fetchall()
    out = []
    for ik, rs, n, rid, ka, kb, nk, ref, wrap in rows:
        at = bt = fmt = None
        if rs:
            at, bt, fmt = texts_of(rid, ref, wrap, ka, kb)
        out.append((ik, ka, kb, nk, at, bt, fmt, rs, n))
        if len(out) >= 5000:
            q.executemany("INSERT INTO inputs (input_key,key_a,key_b,norm_key,a_text,b_text,fmt,"
                          "rules,n_rows) VALUES (?,?,?,?,?,?,?,?,?)", out)
            out = []
    q.executemany("INSERT INTO inputs (input_key,key_a,key_b,norm_key,a_text,b_text,fmt,rules,"
                  "n_rows) VALUES (?,?,?,?,?,?,?,?,?)", out)
    q.execute("DROP TABLE rep")
    q.commit()
    return dict(c)


# --- plan: Spatter -------------------------------------------------------------------------------

def stored_spatter_o1(run: str) -> dict:
    """sweep key -> (R2 ran, Relate transpose violation, crash) from the pair sweep's evals."""
    d = {}
    for f in sorted((DD / f"pairs-{run}-2026-11-07").glob("lane-*/evals.jsonl")):
        for r in read_jsonl(f):
            v = any(x.get("rule") == "R2" and x.get("sub") == "Relate transpose"
                    for x in r.get("violations") or [])
            d[r["key"]] = ("R2" in (r.get("rules_run") or []), v,
                           bool((r.get("crash") or {}).get("crash")))
    return d


def cmd_plan_spatter(a) -> int:
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    sp, fe = ro(CDATA / "spatter.sqlite"), ro(CDATA / "features.sqlite")
    bits = {k: (b, nk) for k, b, nk in fe.execute(
        f"SELECT key, {BITS_SQL}, norm_key FROM features WHERE in_spatter = 1")}
    rows, c = [], Counter()
    for run in ("run1", "run2"):
        st = stored_spatter_o1(run)
        for pid, lane, seed, tbl, i1, i2, h1, h2, k1, k2 in sp.execute(
                "SELECT pair_id, lane, seed, tbl, id1, id2, hex1, hex2, key1, key2 FROM pairs "
                "WHERE swept = 1 AND run = ? ORDER BY pair_id", (run,)):
            skey = hashlib.sha256(f"{h1.upper()}:{h2.upper()}".encode()).hexdigest()[:24]
            s = st.get(skey)
            if s is None:
                o1, src = 0, "missing"
            elif not s[0]:
                o1, src = 0, "r2-not-run"
            else:
                o1, src = int(s[1]), "stored" + ("-crash" if s[2] else "")
            c[f"o1_src_{src}"] += 1
            (ba, na), (bb, nb) = bits[k1], bits[k2]
            f = pair_filters(ba, bb)
            rows.append([pid, "spatter", run, None, "source" if tbl == "t0" else "follow-up",
                         None, f"{run}/{lane}/{seed}/{tbl}/{i1}-{i2}", k1, k2, ukey(k1, k2),
                         ukey(na, nb), f["emp"], f["n2"], f["n1"], f["o2"], o1, src])
    if a.sample:
        rnd = random.Random(SEED)
        keep = []
        for part in sorted({(r[2], r[4]) for r in rows}):
            pr = [r for r in rows if (r[2], r[4]) == part]
            hit = [r for r in pr if any(r[11:16])]
            pick = rnd.sample(pr, min(a.sample // 2, len(pr)))
            ids = {r[0] for r in pick}
            pick += rnd.sample([r for r in hit if r[0] not in ids], min(a.sample // 2, len(hit)))
            keep += pick
        rows = sorted(keep)
    q = new_queue(out / "queue-spatter.sqlite.tmp")
    q.executemany("INSERT INTO rows VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    q.commit()

    def texts(rid, ref, wrap, ka, kb):
        h1, h2 = sp.execute("SELECT hex1, hex2 FROM pairs WHERE pair_id = ?", (rid,)).fetchone()
        return h1, h2, "hex"

    c.update(build_inputs(q, texts))
    c["rows"] = len(rows)
    q.execute("INSERT INTO meta VALUES ('plan', ?)", (jdump({"counts": c, "sample": a.sample,
                                                             "code": code_hashes()}),))
    q.commit()
    q.close()
    os.replace(out / "queue-spatter.sqlite.tmp", out / "queue-spatter.sqlite")
    print("plan-spatter", jdump(c), flush=True)
    return 0


# --- plan: known positives (slice check) ---------------------------------------------------------

def cmd_plan_known(a) -> int:
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    src = DD / "journal-2026-11-09" / "validation" / "inputs" / "known.jsonl"
    rnd = random.Random(SEED)
    by = defaultdict(list)
    for r in read_jsonl(src):
        if r["set"] == "A":  # bare mode only: take A positives whose E5 record crashes bare
            vals = (r["source"].get("e5") or {}).get("before", {}).get("values") or "{}"
            try:
                v = json.loads(vals)
            except json.JSONDecodeError:
                v = {}
            if not any(x == "CRASH" and "ForceCollection" not in k for k, x in v.items()):
                continue
        by[r["set"]].append(r)
    rows, inputs, seen = [], [], {}
    rid = 0
    for s in RULES:
        pick = rnd.sample(by[s], min(a.per, len(by[s])))
        for r in pick:
            for cnd in r["candidates"]:
                ga, gb = (shapely.from_wkt(x) if cnd["fmt"] == "wkt" else
                          shapely.from_wkb(bytes.fromhex(x)) for x in (cnd["a"], cnd["b"]))
                fa, fb = features(ga), features(gb)
                ka, kb = geom_key(ga), geom_key(gb)
                f = pair_filters(bits_of(fa), bits_of(fb))
                ik = ukey(ka, kb)
                rid += 1
                rows.append([rid, "known", s, None, cnd["side"], None, r["row"], ka, kb, ik,
                             ukey(fa["norm_key"], fb["norm_key"]), f["emp"], f["n2"], f["n1"],
                             f["o2"], 0, "compute"])
                if ik in seen:
                    seen[ik]["expect"].add(s)
                    continue
                seen[ik] = {"row": [ik, ka, kb, ukey(fa["norm_key"], fb["norm_key"]), cnd["a"],
                                    cnd["b"], cnd["fmt"], ",".join(rules_for(f)), 1],
                            "expect": {s}}
    q = new_queue(out / "queue-known.sqlite")
    q.executemany("INSERT INTO rows VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    q.executemany("INSERT INTO inputs (input_key,key_a,key_b,norm_key,a_text,b_text,fmt,rules,"
                  "n_rows,o1_compute,expect) VALUES (?,?,?,?,?,?,?,?,?,1,?)",
                  [v["row"] + [",".join(sorted(v["expect"]))] for v in seen.values()])
    q.commit()
    print(f"plan-known: {len(rows)} rows, {len(seen)} inputs", flush=True)
    return 0


# --- plan: E3 (before and after prep) ------------------------------------------------------------

def e3_stored_r2():
    """(lane, orig pair_id) -> (R2 ran, Relate transpose violation, rel_ab, rel_ba)."""
    out = {}
    for lane in range(5):
        db_ = ro(XDIR / "runs" / "e3" / f"lane{lane}.sqlite")
        viol = {r[0] for r in db_.execute("SELECT pair_id FROM violations WHERE rule = 'R2' "
                                          "AND sub = 'Relate transpose'")}
        for pid, rr in db_.execute("SELECT pair_id, rules_run FROM pairs"):
            out[(lane, pid)] = ("R2" in json.loads(rr or "[]"), pid in viol)
        db_.close()
    return out


def cmd_plan_e3_pre(a) -> int:
    """prep/e3-pairs.txt (slice: sampled pair ids; full: absent = all), prep/o1check-todo.jsonl
    (1,000 seeded E3 source pairs where R2 ran, with the stored matrices from pairs.info) and
    prep/nor2.txt (E3 pair ids where R2 did not run: their transposes are computed)."""
    out = Path(a.out)
    (out / "prep").mkdir(parents=True, exist_ok=True)
    e3 = ro(CDATA / "e3.sqlite")
    st = e3_stored_r2()
    pairs = e3.execute("SELECT pair_id, lane, orig_pair_id, a_key, b_key FROM pairs "
                       "ORDER BY pair_id").fetchall()
    nor2 = [p[0] for p in pairs if not st[(p[1], p[2])][0]]
    (out / "prep" / "nor2.txt").write_text("\n".join(map(str, nor2)), encoding="utf-8")
    rnd = random.Random(SEED)
    ran = [p for p in pairs if st[(p[1], p[2])][0]]
    chk = rnd.sample(ran, 1000)
    with (out / "prep" / "o1check-todo.jsonl").open("w", encoding="utf-8") as fh:
        lanes = {}
        for pid, lane, opid, ka, kb in chk:
            lanes.setdefault(lane, ro(XDIR / "runs" / "e3" / f"lane{lane}.sqlite"))
            info = json.loads(lanes[lane].execute("SELECT info FROM pairs WHERE pair_id = ?",
                                                  (opid,)).fetchone()[0] or "{}")
            aw, bw = e3.execute("SELECT a_wkt, b_wkt FROM pairs WHERE pair_id = ?",
                                (pid,)).fetchone()
            fh.write(jdump({"pair_id": pid, "lane": lane, "orig_pair_id": opid, "a": aw,
                            "b": bw, "stored_rel_ab": info.get("rel_ab"),
                            "stored_rel_ba": info.get("rel_ba"),
                            "stored_transpose_violation": st[(lane, opid)][1]}) + "\n")
    if a.sample:
        fe = ro(CDATA / "features.sqlite")
        emp = {k for (k,) in fe.execute("SELECT key FROM features WHERE in_e3 = 1 AND "
                                        "(is_empty OR has_empty_member OR has_line)")}
        sel = set()
        for arm in sorted({r[0] for r in e3.execute("SELECT DISTINCT arm FROM pairs")}):
            ids = [r[0] for r in e3.execute("SELECT pair_id FROM pairs WHERE arm = ?", (arm,))]
            sel |= set(rnd.sample(ids, a.sample // 8))
            ids_set = set(ids)
            hit = [p[0] for p in pairs if p[0] in ids_set and (p[3] in emp or p[4] in emp)]
            sel |= set(rnd.sample(hit, min(a.sample // 8, len(hit))))
        (out / "prep" / "e3-pairs.txt").write_text("\n".join(map(str, sorted(sel))),
                                                   encoding="utf-8")
    print(f"plan-e3-pre: {len(pairs)} pairs, {len(nor2)} without R2, 1000 check pairs, "
          f"sample {a.sample}", flush=True)
    return 0


def cmd_plan_e3(a) -> int:
    out = Path(a.out)
    prep = out / "prep"
    if not (prep / "PREP_DONE").exists():
        print("prep not done", flush=True)
        return 2
    q = new_queue(out / "queue-e3.sqlite.tmp")
    q.create_function("tr", 1, lambda m: tr(m) if m and len(m) == 9 else None,
                      deterministic=True)
    q.execute(f"ATTACH 'file:{quote(str(CDATA / 'e3.sqlite').replace(chr(92), '/'))}"
              "?mode=ro&immutable=1' AS e3")
    q.execute(f"ATTACH 'file:{quote(str(CDATA / 'features.sqlite').replace(chr(92), '/'))}"
              "?mode=ro&immutable=1' AS fe")
    q.executescript("""
      CREATE TABLE sel (pair_id INTEGER PRIMARY KEY);
      CREATE TABLE r2 (lane INTEGER, opid INTEGER, ran INTEGER, viol INTEGER,
                       PRIMARY KEY (lane, opid));
      CREATE TABLE w (k TEXT PRIMARY KEY, hex TEXT, pk TEXT, wh TEXT, wk TEXT, wbits INTEGER,
                      wnorm TEXT);
      CREATE TABLE rel (uk TEXT PRIMARY KEY, k1 TEXT, k2 TEXT, m12 TEXT, m21 TEXT, st TEXT);
      CREATE TABLE gb (k TEXT PRIMARY KEY, bits INTEGER, norm TEXT);
    """)
    sp = prep / "e3-pairs.txt"
    if sp.exists():
        q.executemany("INSERT INTO sel VALUES (?)",
                      [(int(x),) for x in sp.read_text(encoding="utf-8").split()])
    else:
        q.execute("INSERT INTO sel SELECT pair_id FROM e3.pairs")
    q.executemany("INSERT INTO r2 VALUES (?,?,?,?)",
                  [(k[0], k[1], int(v[0]), int(v[1])) for k, v in e3_stored_r2().items()])
    q.commit()
    batch = []
    for r in read_jsonl(prep / "wraps.jsonl"):
        batch.append((r["k"], r["hex"], r["pk"], r["wh"], r["wk"], r.get("wbits"),
                      r.get("wnorm")))
        if len(batch) >= 20000:
            q.executemany("INSERT OR IGNORE INTO w VALUES (?,?,?,?,?,?,?)", batch)
            batch = []
    q.executemany("INSERT OR IGNORE INTO w VALUES (?,?,?,?,?,?,?)", batch)
    batch = []
    for r in read_jsonl(prep / "relates.jsonl"):
        batch.append((ukey(r["k1"], r["k2"]), r["k1"], r["k2"], r["m12"], r["m21"], r["st"]))
        if len(batch) >= 20000:
            q.executemany("INSERT OR IGNORE INTO rel VALUES (?,?,?,?,?,?)", batch)
            batch = []
    q.executemany("INSERT OR IGNORE INTO rel VALUES (?,?,?,?,?,?)", batch)
    q.commit()
    # filter bits of every geometry a row can hold: source geometries from features.sqlite,
    # wrapped ones from prep (features of the wrapped geometry when its key differs)
    q.execute(f"INSERT INTO gb SELECT key, {BITS_SQL}, norm_key FROM fe.features WHERE in_e3 = 1")
    q.execute("INSERT OR IGNORE INTO gb SELECT wk, wbits, wnorm FROM w WHERE wk <> k")
    q.commit()
    # source rows: O1 stored when R2 ran, else computed
    q.execute("""
      INSERT INTO rows (corpus, grp, kind, side, wrap, ref, key_a, key_b, input_key, norm_key,
                        f_emp, f_n2, f_n1, f_o2, f_o1, o1_src)
      SELECT 'e3', p.arm, p.kind, 'source', NULL, CAST(p.pair_id AS TEXT), p.a_key, p.b_key,
        min(p.a_key, p.b_key) || ':' || max(p.a_key, p.b_key),
        min(ga.norm, gb.norm) || ':' || max(ga.norm, gb.norm),
        (ga.bits | gb.bits) & 1 > 0, (ga.bits | gb.bits) & 2 > 0, (ga.bits | gb.bits) & 4 > 0,
        ((ga.bits & 8) > 0 AND (gb.bits & 16) > 0) OR ((gb.bits & 8) > 0 AND (ga.bits & 16) > 0),
        CASE WHEN r.ran THEN r.viol
             WHEN rl.st = 'ok' THEN rl.m12 <> tr(rl.m21)
             ELSE 0 END,
        CASE WHEN r.ran THEN 'stored' WHEN rl.st IS NULL THEN 'missing'
             WHEN rl.st = 'ok' THEN 'computed' ELSE 'computed-' || rl.st END
      FROM sel s JOIN e3.pairs p ON p.pair_id = s.pair_id
      JOIN r2 r ON r.lane = p.lane AND r.opid = p.orig_pair_id
      JOIN gb ga ON ga.k = p.a_key JOIN gb gb ON gb.k = p.b_key
      LEFT JOIN rel rl ON rl.uk = min(p.a_key, p.b_key) || ':' || max(p.a_key, p.b_key)
      ORDER BY p.pair_id""")
    for side in ("a", "b"):
        xa = "wa.wk" if side == "a" else "p.a_key"
        xb = "wb.wk" if side == "b" else "p.b_key"
        q.execute(f"""
          INSERT INTO rows (corpus, grp, kind, side, wrap, ref, key_a, key_b, input_key, norm_key,
                            f_emp, f_n2, f_n1, f_o2, f_o1, o1_src)
          SELECT 'e3', p.arm, p.kind, 'follow-up', '{side}', CAST(p.pair_id AS TEXT), {xa}, {xb},
            min({xa}, {xb}) || ':' || max({xa}, {xb}),
            min(ga.norm, gb.norm) || ':' || max(ga.norm, gb.norm),
            (ga.bits | gb.bits) & 1 > 0, (ga.bits | gb.bits) & 2 > 0, (ga.bits | gb.bits) & 4 > 0,
            ((ga.bits & 8) > 0 AND (gb.bits & 16) > 0) OR ((gb.bits & 8) > 0 AND (ga.bits & 16) > 0),
            CASE WHEN rl.st = 'ok' THEN
              (CASE WHEN rl.k1 = {xa} THEN rl.m12 ELSE rl.m21 END) <>
              tr(CASE WHEN rl.k1 = {xa} THEN rl.m21 ELSE rl.m12 END)
              ELSE 0 END,
            CASE WHEN rl.st IS NULL THEN 'missing' WHEN rl.st = 'ok' THEN 'computed'
                 ELSE 'computed-' || rl.st END
          FROM sel s JOIN e3.pairs p ON p.pair_id = s.pair_id
          JOIN w wa ON wa.k = p.a_key JOIN w wb ON wb.k = p.b_key
          JOIN gb ga ON ga.k = {xa} JOIN gb gb ON gb.k = {xb}
          LEFT JOIN rel rl ON rl.uk = min({xa}, {xb}) || ':' || max({xa}, {xb})
          ORDER BY p.pair_id""")
    q.commit()
    c = Counter({f"rows_{s}_{o}": n for s, o, n in q.execute(
        "SELECT side, o1_src, count(*) FROM rows GROUP BY 1, 2")})
    c["wrap_key_mismatch_pg_vs_corpus"] = q.execute("SELECT count(*) FROM w WHERE pk <> k"
                                                    ).fetchone()[0]
    # cross-corpus dedup: an input already queued for Spatter keeps only rules not run there
    spq = out / "queue-spatter.sqlite"
    sp_rules = {}
    if spq.exists():
        s = ro(spq)
        sp_rules = {k: set((r or "").split(",")) - {""} for k, r in
                    s.execute("SELECT input_key, rules FROM inputs WHERE rules <> ''")}
        s.close()

    def texts(rid, ref, wrap, ka, kb):
        pid = int(ref)
        if wrap is None:
            aw, bw = q.execute("SELECT a_wkt, b_wkt FROM e3.pairs WHERE pair_id = ?",
                               (pid,)).fetchone()
            return aw, bw, "wkt"
        pa, pb = q.execute("SELECT a_key, b_key FROM e3.pairs WHERE pair_id = ?",
                           (pid,)).fetchone()
        ha, wha = q.execute("SELECT hex, wh FROM w WHERE k = ?", (pa,)).fetchone()
        hb, whb = q.execute("SELECT hex, wh FROM w WHERE k = ?", (pb,)).fetchone()
        return (wha if wrap == "a" else ha), (whb if wrap == "b" else hb), "hex"

    c.update(build_inputs(q, texts))
    reuse = []
    for idx, ik, rs in q.execute("SELECT idx, input_key, rules FROM inputs WHERE rules <> ''"
                                 ).fetchall():
        if ik in sp_rules:
            left = [r for r in rs.split(",") if r not in sp_rules[ik]]
            reuse.append((",".join(left), "spatter:" + ",".join(
                r for r in rs.split(",") if r in sp_rules[ik]), idx))
    q.executemany("UPDATE inputs SET rules = ?, reuse = ? WHERE idx = ?", reuse)
    c["inputs_reusing_spatter_results"] = len(reuse)
    q.execute("INSERT INTO meta VALUES ('plan', ?)", (jdump({"counts": c, "code": code_hashes()}),))
    q.commit()
    for t in ("sel", "r2", "rel", "gb"):
        q.execute(f"DROP TABLE {t}")
    q.commit()
    q.execute("DETACH e3")
    q.execute("DETACH fe")
    q.execute("VACUUM")
    q.close()
    os.replace(out / "queue-e3.sqlite.tmp", out / "queue-e3.sqlite")
    print("plan-e3", jdump(c), flush=True)
    return 0


# --- container: prep -----------------------------------------------------------------------------

def relate_batch(db, items):
    """items: [(id, x_text, y_text)] -> [(id, M(x,y), M(y,x), status)]; one statement per batch
    on pinned; a crash or error splits the batch until single pairs are recorded."""
    if not items:
        return []
    r = db.call("pinned", "SELECT o, ST_Relate(x::geometry, y::geometry), ST_Relate(y::geometry, "
                "x::geometry) FROM unnest(%(x)s::text[], %(y)s::text[]) WITH ORDINALITY t(x, y, o) "
                "ORDER BY o", {"x": [i[1] for i in items], "y": [i[2] for i in items]},
                fetch="all")
    if r["ok"]:
        return [(it[0], v[1], v[2], "ok") for it, v in zip(items, r["value"])]
    if len(items) == 1:
        st = "crash" if r["crash"] else f"error:{r['error']}:{(r['message'] or '')[:160]}"
        return [(items[0][0], None, None, st)]
    h = len(items) // 2
    return relate_batch(db, items[:h]) + relate_batch(db, items[h:])


def cmd_prep(a) -> int:
    from scc_ledger import db
    out = Path(a.out)
    prep = out / "prep"
    ver = db.setup("pinned")
    print("pinned:", ver, flush=True)
    e3 = ro(CDATA / "e3.sqlite")
    sp = prep / "e3-pairs.txt"
    sel = None if not sp.exists() else {int(x) for x in sp.read_text(encoding="utf-8").split()}
    work = sqlite3.connect("/tmp/prep.sqlite")
    work.executescript("CREATE TABLE IF NOT EXISTS seen (k TEXT PRIMARY KEY);"
                       "CREATE TABLE IF NOT EXISTS w (k TEXT PRIMARY KEY, hex TEXT, wk TEXT, "
                       "wh TEXT);")
    # 1. wraps
    wpath = prep / "wraps.jsonl"
    n_done = 0
    for r in read_jsonl(wpath):
        work.execute("INSERT OR IGNORE INTO w VALUES (?,?,?,?)", (r["k"], r["hex"], r["wk"],
                                                                 r["wh"]))
        n_done += 1
    work.commit()
    t0 = time.time()
    todo, n = [], 0
    fh = wpath.open("a", encoding="utf-8")

    def flush_wraps(todo):
        r = db.call("pinned", "SELECT o, encode(ST_AsEWKB(g), 'hex'), encode(ST_AsEWKB("
                    "ST_ForceCollection(g)), 'hex') FROM unnest(%(w)s::text[]) WITH ORDINALITY "
                    "t(w, o), LATERAL (SELECT w::geometry g) s ORDER BY o",
                    {"w": [t[1] for t in todo]}, fetch="all")
        if not r["ok"]:
            raise RuntimeError(f"wrap batch failed: {r['error']} {r['message']}")
        rows = []
        for (k, _), (_, hx, wh) in zip(todo, r["value"]):
            g, wg = shapely.from_wkb(bytes.fromhex(hx)), shapely.from_wkb(bytes.fromhex(wh))
            pk, wk = geom_key(g), geom_key(wg)
            rec = {"k": k, "hex": hx, "pk": pk, "wh": wh, "wk": wk}
            if wk != k:
                f = features(wg)
                rec.update(wbits=bits_of(f), wnorm=f["norm_key"])
            fh.write(jdump(rec) + "\n")
            rows.append((k, hx, wk, wh))
        fh.flush()
        work.executemany("INSERT OR IGNORE INTO w VALUES (?,?,?,?)", rows)
        work.commit()

    for pid, ka, kb, aw, bw in e3.execute("SELECT pair_id, a_key, b_key, a_wkt, b_wkt FROM pairs "
                                          "ORDER BY pair_id"):
        if sel is not None and pid not in sel:
            continue
        for k, wkt in ((ka, aw), (kb, bw)):
            if work.execute("INSERT OR IGNORE INTO seen VALUES (?)", (k,)).rowcount == 0:
                continue
            if work.execute("SELECT 1 FROM w WHERE k = ?", (k,)).fetchone():
                continue
            todo.append((k, wkt))
            if len(todo) >= 1000:
                flush_wraps(todo)
                n += len(todo)
                todo = []
                if n % 20000 == 0:
                    print(f"wrap: {n} new geometries, {time.time() - t0:.0f} s", flush=True)
                if (out / "STOP").exists():
                    return 3
    if todo:
        flush_wraps(todo)
        n += len(todo)
    work.commit()
    fh.close()
    print(f"wrap done: {n} new, {n_done} earlier, {time.time() - t0:.0f} s", flush=True)
    # 2. computed transposes: E3 follow-up pairs, E3 source pairs without R2
    rpath = prep / "relates.jsonl"
    work.execute("CREATE TABLE IF NOT EXISTS rel (k TEXT PRIMARY KEY)")
    for r in read_jsonl(rpath):
        work.execute("INSERT OR IGNORE INTO rel VALUES (?)", (ukey(r["k1"], r["k2"]),))
    work.commit()
    nor2 = {int(x) for x in (prep / "nor2.txt").read_text(encoding="utf-8").split()} \
        if (prep / "nor2.txt").exists() else set()
    fh = rpath.open("a", encoding="utf-8")
    todo, n, crashes, t1 = [], 0, 0, time.time()

    def flush_rel(todo):
        nonlocal crashes
        for (k1, k2), m12, m21, st in relate_batch(db, todo):
            crashes += st != "ok"
            fh.write(jdump({"k1": k1, "k2": k2, "m12": m12, "m21": m21, "st": st}) + "\n")
        fh.flush()

    def w_of(k):
        return work.execute("SELECT hex, wk, wh FROM w WHERE k = ?", (k,)).fetchone()

    for pid, ka, kb in e3.execute("SELECT pair_id, a_key, b_key FROM pairs ORDER BY pair_id"):
        if sel is not None and pid not in sel:
            continue
        (ha, wka, wha), (hb, wkb, whb) = w_of(ka), w_of(kb)
        cand = [((wka, wha), (kb, hb)), ((ka, ha), (wkb, whb))]
        if pid in nor2:
            cand.append(((ka, ha), (kb, hb)))
        for (k1, h1), (k2, h2) in cand:
            if work.execute("INSERT OR IGNORE INTO rel VALUES (?)", (ukey(k1, k2),)).rowcount == 0:
                continue
            todo.append(((k1, k2), h1, h2))
            if len(todo) >= 500:
                flush_rel(todo)
                n += len(todo)
                todo = []
                work.commit()
                if n % 20000 == 0:
                    print(f"relate: {n} pairs, {crashes} not ok, {time.time() - t1:.0f} s",
                          flush=True)
                if (out / "STOP").exists():
                    return 3
    flush_rel(todo)
    n += len(todo)
    work.commit()
    fh.close()
    print(f"relate done: {n} new pairs, {crashes} not ok, {time.time() - t1:.0f} s", flush=True)
    # 3. O1 check: computed vs stored transposes on 1,000 seeded E3 source pairs where R2 ran
    chk = list(read_jsonl(prep / "o1check-todo.jsonl"))
    res = relate_batch(db, [(i, c["a"], c["b"]) for i, c in enumerate(chk)])
    with (prep / "o1check.jsonl").open("w", encoding="utf-8") as fo:
        for (i, m12, m21, st), c in zip(res, chk):
            fo.write(jdump({"pair_id": c["pair_id"], "rel_ab": m12, "rel_ba": m21, "st": st,
                            "stored_rel_ab": c["stored_rel_ab"],
                            "stored_rel_ba": c["stored_rel_ba"],
                            "stored_flag": c["stored_transpose_violation"],
                            "computed_flag": None if st != "ok" else m12 != tr(m21)}) + "\n")
    (prep / "PREP_DONE").write_text(jdump({"time": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                           "pinned": ver, "code": code_hashes()}),
                                    encoding="utf-8")
    print("prep done", flush=True)
    return 0


# --- container: run ------------------------------------------------------------------------------

def combine(vs: list[str]) -> str:
    if "holds" in vs:
        return "holds"
    if "rule-error" in vs:
        return "rule-error"
    return "does-not-hold"


def eval_input(rules_mod, db, inp: dict) -> dict:
    a, b, fmt = inp["a_text"], inp["b_text"], inp["fmt"]
    rules = [r for r in (inp["rules"] or "").split(",") if r]
    rec = {"input_key": inp["input_key"], "part": inp["part"], "results": {}, "verdicts": {}}
    t_in = time.perf_counter()
    if inp.get("o1_compute"):
        r = db.call("pinned", "SELECT ST_Relate(%(a)s::geometry, %(b)s::geometry), "
                    "ST_Relate(%(b)s::geometry, %(a)s::geometry)", {"a": a, "b": b})
        flag = r["ok"] and r["value"][0] != tr(r["value"][1])
        rec["o1_computed"] = {"ok": r["ok"], "crash": r["crash"], "error": r["error"],
                              "value": r["value"], "flag": flag}
        if flag and "O1" not in rules:
            rules = [x for x in RULES if x in rules or x == "O1"]
    for rule in rules:
        t0 = time.perf_counter()
        per = {}
        for o, (x, y) in (("ab", (a, b)), ("ba", (b, a))):
            if rule == "A":
                if o == "ba" and per["ab"]["verdict"] == "holds":
                    per[o] = {"verdict": "not-run", "reason": "order ab holds", "evidence": {}}
                    continue
                try:
                    per[o] = rules_mod.rule_a(x, y, False, {})
                except Exception as exc:  # noqa: BLE001  (as run_rule: connection loss etc.)
                    per[o] = rules_mod.res("rule-error",
                                           f"harness: {type(exc).__name__}: {str(exc)[:300]}")
            else:
                per[o] = rules_mod.run_rule(rule, x, y, fmt)
        rec["verdicts"][rule] = combine([per[o]["verdict"] for o in per])
        rec["results"][rule] = {"orders": per, "seconds": round(time.perf_counter() - t0, 3)}
    rec["rules_run"] = rules
    rec["seconds"] = round(time.perf_counter() - t_in, 3)
    return rec


def cmd_run(a) -> int:
    from scc_ledger import db, rules as rules_mod
    out = Path(a.out)
    vers = {t: db.setup(t) for t in ("pinned", "before", "fix")}
    si, sn = (int(x) for x in a.shard.split("/"))
    rdir = out / "results"
    rdir.mkdir(exist_ok=True)
    dest = rdir / f"{a.part}-{si:02d}of{sn:02d}.jsonl"
    done = {r["input_key"] for r in read_jsonl(dest)}
    q = ro(out / f"queue-{a.part}.sqlite")
    cols = ["idx", "input_key", "a_text", "b_text", "fmt", "rules", "o1_compute"]
    todo = [dict(zip(cols, r)) for r in q.execute(
        f"SELECT {','.join(cols)} FROM inputs WHERE (rules <> '' OR o1_compute = 1) "
        "AND idx % ? = ? ORDER BY idx", (sn, si)) if r[1] not in done]
    q.close()
    print(f"run {a.part} shard {si}/{sn}: {len(done)} done, {len(todo)} to evaluate; "
          f"code {code_hashes()}", flush=True)
    (rdir / f"{a.part}-{si:02d}of{sn:02d}.versions.json").write_text(
        json.dumps({"versions": vers, "code": code_hashes()}, indent=1), encoding="utf-8")
    t0 = time.time()
    with dest.open("a", encoding="utf-8") as fh:
        for i, inp in enumerate(todo, 1):
            if (out / "STOP").exists():
                print("STOP file found", flush=True)
                return 3
            inp["part"] = a.part
            rec = eval_input(rules_mod, db, inp)
            fh.write(jdump(rec) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
            if i % 25 == 0 or i == len(todo):
                print(f"[{i}/{len(todo)}] {time.time() - t0:.0f} s; "
                      f"{rec['verdicts']} {rec['seconds']} s", flush=True)
    (rdir / f"{a.part}-{si:02d}of{sn:02d}.done").write_text(
        jdump({"n": len(todo), "seconds": round(time.time() - t0, 1)}), encoding="utf-8")
    return 0


# --- report --------------------------------------------------------------------------------------

def summarize(rec_rule: dict, rule: str) -> dict:
    """Per input and class: verdict, error reasons, V1 vacuous_only, O2 float-only rejection."""
    per = rec_rule["orders"]
    out = {"reasons": [o["reason"] for o in per.values() if o["verdict"] == "rule-error"]}
    if rule == "V1":
        hs = [o for o in per.values() if o["verdict"] == "holds"]
        out["vacuous_only"] = bool(hs) and all(o["evidence"].get("vacuous_only") for o in hs)
    if rule == "O2":
        out["float_only"] = any(o["reason"] == "float witness not confirmed exactly"
                                for o in per.values())
    return out


def cmd_report(a) -> int:
    out = Path(a.out)
    # pass 1 keeps verdicts and per-class summaries only (evidence is streamed in pass 2)
    res, info = {}, {}
    for f in sorted((out / "results").glob("*.jsonl")):
        for r in read_jsonl(f):
            x = res.setdefault(r["input_key"], {"verdicts": {}, "parts": set()})
            x["verdicts"].update(r["verdicts"])
            x["parts"].add(r["part"])
            if r.get("o1_computed"):
                x["o1_computed"] = {"flag": r["o1_computed"].get("flag")}
            info.setdefault(r["input_key"], {}).update(
                {k: summarize(v, k) for k, v in r["results"].items()})
    groups = defaultdict(lambda: defaultdict(Counter))
    dist = defaultdict(lambda: defaultdict(lambda: defaultdict(set)))
    reasons = defaultdict(lambda: defaultdict(Counter))
    o1_src = defaultdict(Counter)
    multi = {}
    per_input = defaultdict(Counter)
    for part in ("known", "spatter", "e3"):
        qp = out / f"queue-{part}.sqlite"
        if not qp.exists():
            continue
        q = ro(qp)
        for (corpus, grp, kind, side, wrap, ik, nk, fe, fn2, fn1, fo2, fo1, osrc) in q.execute(
                "SELECT corpus, grp, kind, side, wrap, input_key, norm_key, f_emp, f_n2, f_n1, "
                "f_o2, f_o1, o1_src FROM rows"):
            fl = {"emp": fe, "n2": fn2, "n1": fn1, "o2": fo2, "o1": fo1}
            r = res.get(ik)
            if part == "known" and r and (r.get("o1_computed") or {}).get("flag"):
                fl["o1"] = 1
            gks = [(corpus, side, "*", "*")]
            if corpus == "e3":
                gks += [(corpus, side, grp, kind), (corpus, side, grp, "*"), (corpus, side, "*", kind)]
            else:
                gks += [(corpus, side, grp, "*")]
            o1_src[(corpus, side)][osrc] += 1
            held = []
            for rule in RULES:
                f = fl[FILTER_OF[rule]]
                v = (r or {}).get("verdicts", {}).get(rule) if f else None
                if f and v is None:
                    v = "pending"
                s = info.get(ik, {}).get(rule, {})
                if v == "holds":
                    held.append(rule)
                for g in gks:
                    c = groups[g][rule]
                    c["scanned"] += 1
                    c["filter"] += bool(f)
                    if v is None:
                        continue
                    c[v] += 1
                    if v == "holds":
                        dist[g][rule]["holds"].add(nk)
                        if rule == "V1":
                            c["holds_vacuous_only" if s.get("vacuous_only") else
                              "holds_not_vacuous"] += 1
                            dist[g][rule]["v1_vac" if s.get("vacuous_only") else
                                          "v1_nonvac"].add(nk)
                    if v == "rule-error":
                        dist[g][rule]["err"].add(nk)
                        for rs in s.get("reasons", []):
                            reasons[g][rule][rs[:120]] += 1
                    if rule == "O2" and v != "holds" and s.get("float_only"):
                        c["o2_float_only_rejected"] += 1
                        dist[g][rule]["o2_float"].add(nk)
            if len(held) > 1:
                m = multi.setdefault(ik, {"input_key": ik, "norm_key": nk, "rules": held,
                                          "rows": Counter()})
                m["rows"][f"{corpus}|{grp}|{kind}|{side}|{wrap}"] += 1
            if r:
                per_input[ik][f"{corpus}|{grp}|{kind}|{side}|{wrap}"] += 1
        q.close()
    table = []
    for g in sorted(groups, key=lambda x: tuple(str(y) for y in x)):
        for rule in RULES:
            c, d = groups[g][rule], dist[g][rule]
            decided = c["scanned"] - c["rule-error"]
            table.append({"corpus": g[0], "side": g[1], "arm_or_run": g[2], "kind": g[3],
                          "class": rule, "pairs_scanned": c["scanned"],
                          "pairs_filter": c["filter"], "rows_holds": c["holds"],
                          "distinct_holds_norm": len(d["holds"]),
                          "rows_rule_error": c["rule-error"], "distinct_rule_error": len(d["err"]),
                          "rows_pending": c["pending"], "decided_pairs": decided,
                          "upper95_if_zero": (round(3 / decided, 8) if c["holds"] == 0 and
                                              decided else None),
                          "v1_rows_vacuous_only": c["holds_vacuous_only"] if rule == "V1" else None,
                          "v1_rows_not_vacuous": c["holds_not_vacuous"] if rule == "V1" else None,
                          "v1_distinct_vacuous_only": len(d["v1_vac"]) if rule == "V1" else None,
                          "v1_distinct_not_vacuous": len(d["v1_nonvac"]) if rule == "V1" else None,
                          "o2_float_only_rejected_rows": c["o2_float_only_rejected"]
                          if rule == "O2" else None,
                          "o2_float_only_rejected_distinct": len(d["o2_float"])
                          if rule == "O2" else None,
                          "error_reasons": jdump(dict(reasons[g][rule].most_common(10)))
                          if reasons[g][rule] else ""})
    with (out / "reach.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(table[0]))
        w.writeheader()
        w.writerows(table)
    with (out / "multi_rule.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["input_key", "norm_key", "rules", "rows"])
        for m in multi.values():
            w.writerow([m["input_key"], m["norm_key"], ",".join(m["rules"]), jdump(m["rows"])])
    # pass 2: one line per result record (an input reusing Spatter results has two records)
    norm = {}
    for part in ("known", "spatter", "e3"):
        if (out / f"queue-{part}.sqlite").exists():
            q = ro(out / f"queue-{part}.sqlite")
            for ik, nk in q.execute("SELECT input_key, norm_key FROM inputs WHERE rules <> '' "
                                    "OR o1_compute = 1"):
                norm[ik] = nk
            q.close()
    with (out / "per_input.jsonl").open("w", encoding="utf-8") as fh:
        for f in sorted((out / "results").glob("*.jsonl")):
            for r in read_jsonl(f):
                ik = r["input_key"]
                ka, kb = ik.split(":")
                fh.write(jdump({"input_key": ik, "geometry_keys": [ka, kb],
                                "norm_key": norm.get(ik), "record_part": r["part"],
                                "rows": per_input.get(ik, {}),
                                "verdicts_all_records": res[ik]["verdicts"],
                                "o1_computed": r.get("o1_computed"),
                                "verdicts": r["verdicts"], "results": r["results"]}) + "\n")
    known = {}
    if (out / "queue-known.sqlite").exists():
        # a known row (one or two candidates, e.g. t0 and t1) holds when one candidate holds
        q = ro(out / "queue-known.sqlite")
        by_row = defaultdict(list)
        for s, ref, ik in q.execute("SELECT grp, ref, input_key FROM rows"):
            by_row[(s, ref)].append(ik)
        for (s, ref), iks in by_row.items():
            vs = [res[ik]["verdicts"].get(s) or "not-run" if ik in res else "missing"
                  for ik in dict.fromkeys(iks)]
            known.setdefault(s, Counter())[combine(vs) if all(
                v in ("holds", "does-not-hold", "rule-error") for v in vs) and vs else
                ("holds" if "holds" in vs else "|".join(sorted(set(vs))))] += 1
        q.close()
    chk = list(read_jsonl(out / "prep" / "o1check.jsonl"))
    o1check = {"pairs": len(chk),
               "computed_ok": sum(c["st"] == "ok" for c in chk),
               "flag_agree": sum(c["st"] == "ok" and c["computed_flag"] == c["stored_flag"]
                                 for c in chk),
               "matrices_equal_stored": sum(c["st"] == "ok" and c["rel_ab"] == c["stored_rel_ab"]
                                            and c["rel_ba"] == c["stored_rel_ba"] for c in chk),
               "stored_flag_true": sum(bool(c["stored_flag"]) for c in chk)}
    rep = {"inputs_with_results": len(res), "known_check": {k: dict(v) for k, v in known.items()},
           "o1_check": o1check, "o1_filter_source": {f"{k[0]}|{k[1]}": dict(v) for k, v in
                                                     o1_src.items()},
           "multi_rule_inputs": len(multi), "code": code_hashes()}
    (out / "report.json").write_text(json.dumps(rep, indent=1), encoding="utf-8")
    print(json.dumps(rep, indent=1), flush=True)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["plan-spatter", "plan-known", "plan-e3-pre", "plan-e3",
                                    "prep", "run", "report"])
    ap.add_argument("--out", required=True)
    ap.add_argument("--sample", type=int, default=0)
    ap.add_argument("--per", type=int, default=4)
    ap.add_argument("--part", default="spatter")
    ap.add_argument("--shard", default="0/1")
    a = ap.parse_args(argv)
    return {"plan-spatter": cmd_plan_spatter, "plan-known": cmd_plan_known,
            "plan-e3-pre": cmd_plan_e3_pre, "plan-e3": cmd_plan_e3, "prep": cmd_prep,
            "run": cmd_run, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())

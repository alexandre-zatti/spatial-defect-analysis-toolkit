"""Reading one seed folder (input contract) and Spatter's result log.

Seed folder: t0.csv, t1.csv (header id,valid,hexewkb; empty hexewkb = NULL geom), log.tar.gz
(Spatter's /log tree: log/spatter/result-*.log and log/trigger-cases/<records>), summary.json.
The archive is read in memory: Spatter's file names contain ':'.

Result-log model (Spatter's Executor and Log, commit 39667595, plus the probe patch): each
statement is one unprefixed line; notes start with "-- ". A statement's fate is read from the
notes before the next statement:
  - "... check_recovery_status end"             crash (Spatter reconnected: settings lost)
  - "SPATTER-PROBE unknown database error ..."  skipped by the patch (reconnect + restore)
  - "['TopologyException', ...]" (Execute)      error
  - a rows note "[...]" or a status note        success
  - nothing but a time note                      error from Spatter's allow-list (Spatter
                                                 reconnected: settings lost)
`SET enable_seqscan = false;` sets the session flag; a crash or an allow-listed error clears it
(Spatter's connect() opens a new session); the patch's skip path restores it.
"""
from __future__ import annotations

import csv
import io
import json
import re
import tarfile
from pathlib import Path

_TIME = re.compile(r"^-?\d+(\.\d+)?(e-?\d+)?$")
_INDEX = re.compile(r"^CREATE INDEX (t\d+)_idx ON \1 USING (\w+) \(geom\)", re.I)
_REC = re.compile(r"-(crash-)?(\d+)$")


def norm(sql: str) -> str:
    return " ".join(sql.split()).strip()


def read_csv(path: Path) -> list[tuple]:
    rows = []
    with path.open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            i = int(r["id"]) if r["id"] not in ("", None) else None
            v = (r.get("valid") or "").strip().lower()
            valid = True if v in ("t", "true", "1") else False if v in ("f", "false", "0") else None
            h = (r.get("hexewkb") or "").strip() or None
            rows.append((i, valid, h))
    return rows


def read_seed(folder: Path) -> dict:
    out = {"folder": str(folder), "seed": folder.name, "t0": read_csv(folder / "t0.csv"),
           "t1": read_csv(folder / "t1.csv"), "records": [], "result_log": None,
           "summary": None}
    if (folder / "summary.json").exists():
        out["summary"] = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    with tarfile.open(folder / "log.tar.gz", "r:gz") as tf:
        logs = []
        for m in tf.getmembers():
            if not m.isfile():
                continue
            name = m.name.lstrip("./")
            data = tf.extractfile(m).read().decode("utf-8", errors="replace")
            if name.startswith("log/trigger-cases/"):
                base = name.rsplit("/", 1)[1]
                mm = _REC.search(base)
                d = json.loads(data)
                kind = "crash" if "crash" in d else "discrepancy"
                out["records"].append({"record": base, "kind": kind,
                                       "induce": int(mm.group(2)) if mm else None, "json": d})
            elif re.match(r"log/spatter/result-.*\.log$", name):
                logs.append((name, data))
        logs.sort()
        if len(logs) > 1:
            out["warning"] = f"{len(logs)} result logs; using {logs[0][0]}"
        if logs:
            out["result_log_name"], out["result_log"] = logs[0]
    out["records"].sort(key=lambda r: (r["induce"] if r["induce"] is not None else 10**9,
                                       r["record"]))
    return out


def parse_log(text: str) -> dict:
    """Statements with outcome and session flag, discrepancy notes, index types, config."""
    stmts, discs, index_types, config = [], [], {}, None
    seqscan_off = False
    cur = None

    def close(st):
        nonlocal seqscan_off
        if st is None:
            return
        if st["outcome"] is None:
            st["outcome"] = "ok" if st["result_seen"] else "error"
            if st["outcome"] == "error":
                seqscan_off = False              # allow-listed error: Spatter reconnected
        if st["outcome"] == "ok" and re.match(r"SET enable_seqscan\s*=\s*false", st["text"],
                                                re.I):
            seqscan_off = True
        st["seqscan_off_after"] = seqscan_off

    for ln in text.splitlines():
        if ln.startswith("-- ") or ln == "--":
            note = ln[3:].strip()
            if cur is None:
                if note.startswith("{") and config is None:
                    try:
                        config = json.loads(note)
                    except ValueError:
                        pass
                continue
            if note.endswith("check_recovery_status end"):
                cur["outcome"] = "crash"
                seqscan_off = False
            elif note.startswith("SPATTER-PROBE unknown database error"):
                cur["outcome"] = "skipped"
                seqscan_off = True               # the patch restores the seed's setting
            elif note.startswith("SPATTER-PROBE"):
                pass
            elif note.startswith("Error in geometry relations"):
                counts = [s for s in stmts + [cur] if s["kind"] == "count"]
                discs.append({"note": note, "q1": counts[-2]["i"] if len(counts) > 1 else None,
                              "q2": counts[-1]["i"] if counts else None})
            elif note.startswith("['") and cur["outcome"] is None:
                cur["outcome"] = "error"
                seqscan_off = False
            elif _TIME.match(note):
                pass
            elif cur["outcome"] is None:
                cur["result_seen"] = True
            continue
        if not ln.strip():
            continue
        close(cur)
        if cur is not None:
            stmts.append(cur)
        text_ = ln.strip()
        if text_.upper().startswith("SELECT COUNT(*)"):
            kind = "count"
        else:
            kind = text_.split(None, 1)[0].lower()
        m = _INDEX.match(text_)
        if m:
            index_types[m.group(1)] = m.group(2).upper()
        cur = {"i": len(stmts), "text": text_, "kind": kind, "outcome": None,
               "result_seen": False, "seqscan_off_before": seqscan_off}
    close(cur)
    if cur is not None:
        stmts.append(cur)
    return {"statements": stmts, "discrepancies": discs, "index_types": index_types,
            "config": config}


def insert_errors(stmts: list[dict]) -> list[str]:
    """Spatter's InsertErrorBox.errors for the seed, from the insert statements it logged
    (UseSetPoint / UseDumpRings are called when those inserts are chosen)."""
    errs = []
    for s in stmts:
        if s["kind"] != "insert":
            continue
        if "ST_SetPoint(" in s["text"] and "Line has no points" not in errs:
            errs += ["Line has no points", "First argument must be a LINESTRING"]
        if "ST_DumpRings(" in s["text"] and "Input is not a polygon" not in errs:
            errs.append("Input is not a polygon")
    return errs


def link(seed: dict, log: dict) -> None:
    """Attach log positions to records, in induce order.

    Discrepancy record k <-> k-th "Error in geometry relations" note; its query1/query2 must
    equal the two COUNT statements before the note. Crash record <-> the next crashed
    statement whose text is the record's `crash` statement (or one ';'-part of it)."""
    stmts = log["statements"]
    discs = iter(log["discrepancies"])
    crash_pos = 0
    for r in seed["records"]:
        if r["kind"] == "discrepancy":
            d = next(discs, None)
            r["log"] = d
            if d is None or d["q1"] is None:
                r["link_error"] = "no matching discrepancy note in the result log"
                continue
            q1, q2 = stmts[d["q1"]], stmts[d["q2"]]
            if norm(q1["text"]) != norm(r["json"]["query1"]) or \
                    norm(q2["text"]) != norm(r["json"]["query2"]):
                r["link_error"] = "query text differs from the log statements"
            r["q1_stmt"], r["q2_stmt"] = q1, q2
            r["crashed"] = [q["i"] for q in (q1, q2) if q["outcome"] == "crash"]
        else:
            want = norm(r["json"].get("crash") or "")
            hit = None
            for s in stmts[crash_pos:]:
                if s["outcome"] != "crash":
                    continue
                t = norm(s["text"]).rstrip(";").strip()
                if t and (t == want.rstrip(";").strip() or t in want):
                    hit = s
                    break
            if hit is None:
                r["link_error"] = "crash statement not found among crashed log statements"
            else:
                r["stmt"] = hit
                crash_pos = hit["i"] + 1
    # crash-induced discrepancies: attribute to the crash record linked to the crashed query
    by_stmt = {r["stmt"]["i"]: r["record"] for r in seed["records"]
               if r["kind"] == "crash" and r.get("stmt")}
    for r in seed["records"]:
        if r["kind"] == "discrepancy" and r.get("crashed"):
            r["attributed_to"] = [by_stmt.get(i) for i in r["crashed"]]

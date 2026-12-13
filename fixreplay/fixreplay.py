"""Fix replay driver:
when an upstream fix merges, the class's Q1 inputs must fail before and pass after on PostGIS
images with GEOS built at the fix commit and at its parent.

Host side (Python with requirements.txt; Docker). For each of four targets, in order:
  before-faaaad0b  parent of the GEOS PR #1601 merge (fix for #1599, class B)
  fix-695a1909     merge of PR #1601
  before-b6754aa2  parent of the PR #1615 merge (fix for #1595 O1 and #1597 N2); holds #1601
  fix-35fa80c9     merge of PR #1615; holds #1601
one throwaway PostGIS container of the image (label scc.fixreplay=1, --pull never, X's server
flags and ulimit core 1 as the Q1 compose files), a GEOS verification before use (commit marker
/_tavs_geos_commit.txt and image label, the GEOS libraries the backend maps against the build
record's checksums, as tavs/replay_fix.verify), the frozen ledger rules on every input in a
scc-match-runner container sharing the server's network (replay_eval.py), the same verification
after, then removal of both containers. One PostGIS container at a time.

Inputs: the items Q1 "Sees" drew (journal-2026-11-09/q1/sees/draw/drawn.jsonl) for the classes
B, O1, N2, V1, Crash1594, O2 and N1 (class A out of scope), with the stored texts Q1 used.

  fixreplay.py run --out O [--per-class n] [--targets label,label]
               [--inputs FILE [--classes c,c]]
  fixreplay.py report --out O          (rebuild results.csv, details.jsonl, summary.md)

--inputs (optional; without it the behaviour is the one above): a JSONL list already in the
inputs.jsonl format (build_all_inputs.py writes one holding every triggering input of B, O1 and
N2) replaces the draw; --classes keeps only those classes (default: the classes in the file).
The expectation then covers only the classes run, and the summary adds one line per deviating
item with its status on every image.

Outputs in O: EXPECTATION.txt (written before any target runs), inputs.jsonl, inputs.csv,
raw/<label>.jsonl (+ .setup.json), targets.json, results.csv, details.jsonl, summary.md,
logs/. Exit code 0 when every target verified before and after and every item ran; 3 on a
verification failure; 1 on an exception or a runner failure.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import traceback
from collections import Counter, defaultdict
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
P = Path(__file__).resolve().parents[1]
D = Path(os.environ.get("SCC_DATA_DIR", "data"))
LEDGER = P / "ledger"
XDIR = D / "journal-2026-11-09" / "cell1" / "x"      # copy of the tavs package, mounted at /x
if not XDIR.exists() and os.environ.get("SCC_X_DIR"):
    XDIR = Path(os.environ["SCC_X_DIR"]).resolve()
DRAWN = D / "journal-2026-11-09" / "q1" / "sees" / "draw" / "drawn.jsonl"
RUNNER_IMAGE = "scc-match-runner"
LABEL = "scc.fixreplay=1"
TARGETS = [("before-faaaad0b", "tavs-geos:before-faaaad0b", "faaaad0b"),
           ("fix-695a1909", "tavs-geos:fix-695a1909", "695a1909"),
           ("before-b6754aa2", "tavs-geos:before-b6754aa2", "b6754aa2"),
           ("fix-35fa80c9", "tavs-geos:fix-35fa80c9", "35fa80c9")]
CONTROL = "before-faaaad0b"
CLASSES = ["B", "O1", "N2", "V1", "Crash1594", "O2", "N1"]
LABELS = [t[0] for t in TARGETS]
EXPECTATION_FIXED = ("B holds on every input on before-faaaad0b and on none on fix-695a1909, "
                     "before-b6754aa2 and fix-35fa80c9. O1 and N2 hold on every input on "
                     "before-faaaad0b, fix-695a1909 and before-b6754aa2 and on none on "
                     "fix-35fa80c9.")
EXPECTATION_OPEN = ("V1, Crash1594, O2 and N1 (issues still open) hold on every input on all "
                    "four images.")
EXPECTATION = EXPECTATION_FIXED + " " + EXPECTATION_OPEN
FIXED_CLASSES = ("B", "O1", "N2")
# "all": the class holds on every input of the image; "none": on no input
EXPECT = {"B": {"before-faaaad0b": "all", "fix-695a1909": "none", "before-b6754aa2": "none",
                "fix-35fa80c9": "none"},
          **{c: {"before-faaaad0b": "all", "fix-695a1909": "all", "before-b6754aa2": "all",
                 "fix-35fa80c9": "none"} for c in ("O1", "N2")},
          **{c: {lab: "all" for lab in LABELS} for c in ("V1", "Crash1594", "O2", "N1")}}
STATUSES = ["holds", "does-not-hold", "crash", "rule-error"]
SERVER_FLAGS = ["postgres", "-c", "fsync=off", "-c", "synchronous_commit=off", "-c",
                "full_page_writes=off"]


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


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


def sha256_file(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def log(out: Path, msg: str):
    line = f"{now()} {msg}"
    print(line, flush=True)
    (out / "logs").mkdir(parents=True, exist_ok=True)
    with (out / "logs" / "driver.log").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def sh(cmd: list[str], timeout: float = 120, input_: str | None = None):
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, input=input_)


# --- inputs ------------------------------------------------------------------------------------

def build_inputs_from(out: Path, src: Path, classes: list[str],
                      per_class: int | None) -> list[dict]:
    """--inputs: items already in the inputs.jsonl format, kept as they are (no field changed),
    filtered to `classes`, at most per_class per class in file order."""
    rows, seen = [], Counter()
    for d in read_jsonl(src):
        c = d["class"]
        if c not in classes:
            continue
        if per_class is not None and seen[c] >= per_class:
            continue
        seen[c] += 1
        rows.append(d)
    if len({r["item"] for r in rows}) != len(rows):
        raise ValueError(f"{src}: item ids are not unique")
    rows.sort(key=lambda r: (CLASSES.index(r["class"]), r["item"]))
    tmp = out / "inputs.jsonl.tmp"
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        for r in rows:
            fh.write(jdump(r) + "\n")
    os.replace(tmp, out / "inputs.jsonl")
    cnt = Counter((r["class"], r["source"], r["pool"]) for r in rows)
    with (out / "inputs.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["class", "source", "pool", "items"])
        for (c, s, p), n in sorted(cnt.items(), key=lambda x: (CLASSES.index(x[0][0]), x[0])):
            w.writerow([c, s, p, n])
    return rows


def build_inputs(out: Path, per_class: int | None) -> list[dict]:
    rows, seen = [], Counter()
    for d in read_jsonl(DRAWN):
        c = d["class"]
        if c not in CLASSES:
            continue
        if per_class is not None and seen[c] >= per_class:
            continue
        seen[c] += 1
        rr = d.get("rule_result") or {}
        rows.append({"item": d["item"], "class": c, "source": d["corpus"], "pool": d["pool"],
                     "rank": d["rank"], "input_id": d["input_id"], "input_key": d["input_key"],
                     "norm_key": d["norm_key"], "combo": d["combo"], "a_text": d["a_text"],
                     "b_text": d["b_text"], "fmt": d["fmt"],
                     "q1": {"verdict": d["verdicts"].get(c),
                            "orders": {o: r.get("verdict") for o, r in
                                       (rr.get("orders") or {}).items()},
                            "seconds": rr.get("seconds")}})
    rows.sort(key=lambda r: (CLASSES.index(r["class"]), r["item"]))
    tmp = out / "inputs.jsonl.tmp"
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        for r in rows:
            fh.write(jdump(r) + "\n")
    os.replace(tmp, out / "inputs.jsonl")
    cnt = Counter((r["class"], r["source"], r["pool"]) for r in rows)
    with (out / "inputs.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["class", "source", "pool", "items"])
        for (c, s, p), n in sorted(cnt.items(), key=lambda x: (CLASSES.index(x[0][0]), x[0])):
            w.writerow([c, s, p, n])
    return rows


def ledger_check() -> dict:
    """The frozen ledger SHA256SUMS against the files (read only)."""
    bad, n = [], 0
    for line in (LEDGER / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        m = re.match(r"^([0-9a-f]{64}) \*?(.+)$", line.strip())
        if not m:
            continue
        n += 1
        f = LEDGER / m.group(2)
        if not f.exists() or sha256_file(f) != m.group(1):
            bad.append(m.group(2))
    return {"files": n, "mismatch": bad, "ok": not bad,
            "sha256sums_sha256": sha256_file(LEDGER / "SHA256SUMS")}


# --- containers --------------------------------------------------------------------------------

class Server:
    def __init__(self, label: str, image: str):
        self.label, self.image = label, image
        self.name = f"scc-fixreplay-{label}-{os.getpid()}"
        self.run_cmd = ["docker", "run", "-d", "--pull", "never", "--name", self.name,
                        "--label", LABEL, "-e", "POSTGRES_PASSWORD=postgis", "--shm-size",
                        "256m", "--ulimit", "core=1", self.image] + SERVER_FLAGS

    def start(self):
        r = sh(self.run_cmd, timeout=120)
        if r.returncode != 0:
            raise RuntimeError(f"docker run failed for {self.image}: {r.stderr.strip()[:500]}")
        self.id = r.stdout.strip()

    def exec(self, cmd: str, user: str | None = None, input_: str | None = None,
             timeout: float = 120) -> subprocess.CompletedProcess:
        c = ["docker", "exec"] + (["-i"] if input_ is not None else []) + \
            (["-u", user] if user else []) + [self.name, "sh", "-c", cmd]
        return sh(c, timeout=timeout, input_=input_)

    def wait_ready(self, limit_s: float = 240) -> float:
        """pg_isready over TCP twice in a row (the image's init phase listens on the socket
        only, then restarts)."""
        t0, ok = time.monotonic(), 0
        while time.monotonic() - t0 < limit_s:
            r = self.exec("pg_isready -h localhost -U postgres -d postgres", timeout=30)
            ok = ok + 1 if r.returncode == 0 else 0
            if ok >= 2:
                return round(time.monotonic() - t0, 1)
            st = sh(["docker", "inspect", "-f", "{{.State.Running}}", self.name], timeout=30)
            if st.stdout.strip() != "true":
                raise RuntimeError(f"{self.name} stopped: "
                                   f"{sh(['docker', 'logs', '--tail', '30', self.name]).stderr[-800:]}")
            time.sleep(1.5)
        raise RuntimeError(f"{self.name}: not ready after {limit_s:.0f} s")

    def remove(self) -> str:
        r = sh(["docker", "rm", "-f", self.name], timeout=120)
        return "removed" if r.returncode == 0 else f"rm failed: {r.stderr.strip()[:200]}"


def image_info(image: str) -> dict:
    r = sh(["docker", "image", "inspect", image, "--format", "{{json .}}"], timeout=60)
    if r.returncode != 0:
        return {"error": r.stderr.strip()[:300]}
    j = json.loads(r.stdout)
    return {"id": j.get("Id"), "repo_digests": j.get("RepoDigests"),
            "repo_tags": j.get("RepoTags"), "created": j.get("Created"),
            "labels": (j.get("Config") or {}).get("Labels")}


def _sha_map(text: str) -> dict:
    out = {}
    for line in (text or "").splitlines():
        m = re.match(r"^([0-9a-f]{64})\s+\*?(\S+)\s*$", line.strip())
        if m:
            out[m.group(2)] = m.group(1)
    return out


VERIFY_SQL = r"""CREATE EXTENSION IF NOT EXISTS postgis;
SELECT 'FULL=' || postgis_full_version();
SELECT 'GEOS=' || postgis_geos_version();
SELECT 'PKGLIB=' || setting FROM pg_config WHERE name = 'PKGLIBDIR';
SELECT 'PROBIN=' || probin FROM pg_proc WHERE proname = 'postgis_geos_version' LIMIT 1;
SELECT pg_backend_pid() AS bpid \gset
\echo PID=:bpid
\setenv BPID :bpid
\! echo MAPS_BEGIN; grep -i geos /proc/$BPID/maps | awk '{print $6}' | sort -u; echo MAPS_END
"""


def verify(c: Server, prefix: str, label_commit: str | None) -> dict:
    """GEOS verification of a running throwaway container (tavs/replay_fix.verify, checks
    reproduced): a fresh backend that loaded postgis-3.so maps exactly libgeos and libgeos_c,
    libgeos_c is the one ldd resolves, their checksums equal the image's build record, the
    marker names the expected commit and equals the image label."""
    v: dict = {"time": now()}
    r = c.exec("psql -X -q -At -v ON_ERROR_STOP=1 -U postgres -d postgres", user="postgres",
               input_=VERIFY_SQL)
    v["psql_exit"] = r.returncode
    kv, maps, inmaps = {}, [], False
    for line in r.stdout.splitlines():
        if line == "MAPS_BEGIN":
            inmaps = True
        elif line == "MAPS_END":
            inmaps = False
        elif inmaps:
            maps.append(line.strip())
        elif "=" in line and line.split("=", 1)[0] in ("FULL", "GEOS", "PKGLIB", "PROBIN", "PID"):
            k, val = line.split("=", 1)
            kv[k] = val
    if r.returncode != 0 or "FULL" not in kv:
        v.update(ok=False, problems=[f"version query failed: {r.stderr.strip()[:400]}"])
        return v
    lib = kv["PROBIN"].replace("$libdir", kv["PKGLIB"])
    lib = lib if lib.endswith(".so") else lib + ".so"
    v.update(postgis_full_version=kv["FULL"], postgis_geos_version=kv["GEOS"],
             backend_pid=kv.get("PID"), postgis_library=lib)
    v["mapped_geos_files"] = [p for p in maps if p.startswith("/")]
    v["ldd"] = c.exec(f"ldd {lib} | grep -i -E 'geos|not found'").stdout
    resolved = {}
    for line in v["ldd"].splitlines():
        m = re.match(r"^\s*(\S*geos\S*)\s*=>\s*(\S+)", line)
        if m:
            resolved[m.group(1)] = m.group(2)
    v["ldd_resolved"] = resolved
    files = sorted(set(resolved.values()) | set(v["mapped_geos_files"]))
    real = c.exec("for f in " + " ".join(files) + "; do echo \"$f $(readlink -f $f)\"; done"
                  ).stdout if files else ""
    v["realpath"] = dict(line.split(" ", 1) for line in real.splitlines() if " " in line)
    reals = sorted(set(v["realpath"].values()))
    v["sha256"] = _sha_map(c.exec("sha256sum " + " ".join(reals)).stdout) if reals else {}
    v["marker_commit"] = c.exec("cat /_tavs_geos_commit.txt 2>/dev/null || true").stdout.strip() \
        or None
    build = c.exec("cat /_tavs_geos_build.txt 2>/dev/null || true").stdout
    v["build_record_head"] = "\n".join(build.splitlines()[:3])
    v["build_sha256"] = {Path(k).name: h for k, h in
                         _sha_map(build.split("sha256 of the built libraries:", 1)[-1]).items()} \
        if build else {}
    problems = []
    if "not found" in v["ldd"]:
        problems.append("ldd reports a missing library")
    capi_ldd = next((v["realpath"].get(p) for k, p in resolved.items()
                     if k.startswith("libgeos_c")), None)
    capi_mapped = [v["realpath"].get(p, p) for p in v["mapped_geos_files"]
                   if Path(p).name.startswith("libgeos_c")]
    v["libgeos_c_ldd"], v["libgeos_c_mapped"] = capi_ldd, capi_mapped
    if not capi_ldd:
        problems.append("ldd does not resolve libgeos_c for the PostGIS library")
    if capi_mapped != [capi_ldd]:
        problems.append(f"backend maps libgeos_c {capi_mapped}, ldd resolves {capi_ldd}")
    if len(v["mapped_geos_files"]) != 2:
        problems.append(f"backend maps {len(v['mapped_geos_files'])} GEOS files, expected 2")
    mc = v["marker_commit"] or ""
    if not mc.startswith(prefix):
        problems.append(f"marker {mc!r} does not start with {prefix}")
    if label_commit and mc != label_commit:
        problems.append(f"marker {mc!r} != image label tavs.geos.commit {label_commit}")
    if not v["build_sha256"]:
        problems.append("no build record with library checksums")
    for p in v["mapped_geos_files"]:
        rp = v["realpath"].get(p, p)
        want = v["build_sha256"].get(Path(rp).name)
        if v["sha256"].get(rp) != want:
            problems.append(f"{rp}: sha256 {v['sha256'].get(rp)} != build record {want}")
    v["geos_version_names_commit"] = ("g" + mc[:7]) in (kv["GEOS"] or "") or \
        ("g" + mc[:7]) in (kv["FULL"] or "")
    v["problems"] = problems
    v["ok"] = not problems
    return v


def run_runner(c: Server, label: str, out: Path) -> dict:
    name = f"scc-fixreplay-run-{label}-{os.getpid()}"
    cmd = ["docker", "run", "--rm", "--pull", "never", "--name", name, "--label", LABEL,
           "--network", f"container:{c.name}",
           "-e", "PGPASSWORD=postgis", "-e", "PYTHONDONTWRITEBYTECODE=1",
           "-e", "PYTHONUNBUFFERED=1", "-e", "SCC_X=/x", "-e", "SCC_LEDGER=/ledger",
           "-e", "SCC_PINNED_HOST=127.0.0.1", "-e", "SCC_BEFORE_HOST=127.0.0.1",
           "-e", "SCC_FIX_HOST=127.0.0.1",
           "-v", f"{LEDGER.as_posix()}:/ledger:ro", "-v", f"{XDIR.as_posix()}:/x:ro",
           "-v", f"{HERE.as_posix()}:/fixreplay:ro", "-v", f"{out.as_posix()}:/out",
           RUNNER_IMAGE, "python", "-I", "/fixreplay/replay_eval.py", "--out", "/out",
           "--target", label]
    lp = out / "logs" / f"runner-{label}.log"
    t0 = time.time()
    with lp.open("a", encoding="utf-8") as fh:
        fh.write(f"{now()} {' '.join(cmd)}\n")
        fh.flush()
        try:
            p = subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT, timeout=4 * 3600)
            code = p.returncode
        except subprocess.TimeoutExpired:
            sh(["docker", "rm", "-f", name])
            code = "timeout"
    return {"runner_exit": code, "runner_seconds": round(time.time() - t0, 1),
            "runner_cmd": " ".join(cmd), "runner_log": str(lp)}


def run_target(label: str, image: str, prefix: str, out: Path, n_items: int) -> dict:
    rec = {"label": label, "image": image, "expected_prefix": prefix, "start": now(),
           "image_info": image_info(image)}
    label_commit = ((rec["image_info"].get("labels") or {}).get("tavs.geos.commit"))
    c = Server(label, image)
    rec["container"] = c.name
    rec["docker_run"] = " ".join(c.run_cmd)
    try:
        c.start()
        cid = sh(["docker", "inspect", "-f", "{{.Image}}", c.name]).stdout.strip()
        rec["container_image_id"] = cid
        rec["ready_s"] = c.wait_ready()
        rec["verify_before"] = verify(c, prefix, label_commit)
        log(out, f"[{label}] verify before: ok={rec['verify_before']['ok']} "
                 f"marker={rec['verify_before'].get('marker_commit')} "
                 f"problems={rec['verify_before'].get('problems')}")
        if not rec["verify_before"]["ok"]:
            rec["skipped"] = "verification before use failed"
            return rec
        rec.update(run_runner(c, label, out))
        done = {r["item"] for r in read_jsonl(out / "raw" / f"{label}.jsonl")}
        rec["items_done"] = len(done)
        log(out, f"[{label}] runner exit {rec['runner_exit']}, {len(done)}/{n_items} items, "
                 f"{rec['runner_seconds']} s")
        st = sh(["docker", "inspect", "-f", "{{.State.Running}} {{.RestartCount}}", c.name])
        rec["server_state_after"] = st.stdout.strip()
        rec["verify_after"] = verify(c, prefix, label_commit)
        log(out, f"[{label}] verify after: ok={rec['verify_after']['ok']} "
                 f"marker={rec['verify_after'].get('marker_commit')}")
    except Exception as exc:  # noqa: BLE001
        rec["exception"] = f"{type(exc).__name__}: {exc}"[:800]
        rec["traceback"] = traceback.format_exc()[-1500:]
        log(out, f"[{label}] exception: {rec['exception']}")
    finally:
        rec["cleanup"] = c.remove()
        rec["end"] = now()
    return rec


# --- report ------------------------------------------------------------------------------------

def report(out: Path, meta: dict) -> dict:
    items = list(read_jsonl(out / "inputs.jsonl"))
    tj = out / "targets.json"
    recs = json.loads(tj.read_text(encoding="utf-8")) if tj.exists() else []
    rec_of = {r["label"]: r for r in recs}
    run_labels = [lab for lab in LABELS if lab in rec_of]
    raw = {lab: {r["item"]: r for r in read_jsonl(out / "raw" / f"{lab}.jsonl")}
           for lab in run_labels}
    rows = []
    with (out / "details.jsonl").open("w", encoding="utf-8", newline="\n") as fd:
        for it in items:
            for lab in run_labels:
                r = raw[lab].get(it["item"])
                st = r["status"] if r else "not-run"
                rows.append({"class": it["class"], "source": it["source"],
                             "input_id": it["input_id"], "image": lab, "status": st,
                             "pool": it["pool"], "item": it["item"],
                             "status_ab": (r or {}).get("order_status", {}).get("ab"),
                             "status_ba": (r or {}).get("order_status", {}).get("ba")})
                fd.write(jdump({"item": it["item"], "class": it["class"], "source": it["source"],
                                "pool": it["pool"], "input_id": it["input_id"],
                                "input_key": it["input_key"], "image": lab,
                                "image_ref": rec_of[lab]["image"], "status": st,
                                "q1": it["q1"], "result": r}) + "\n")
    with (out / "results.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["class", "source", "input_id", "image", "status",
                                           "pool", "item", "status_ab", "status_ba"])
        w.writeheader()
        w.writerows(rows)
    # tables
    cnt = defaultdict(Counter)
    for r in rows:
        cnt[(r["class"], r["image"])][r["status"]] += 1
    devs = []
    for r in rows:
        exp = EXPECT[r["class"]][r["image"]]
        if r["status"] == "not-run":
            devs.append((r, exp))
        elif exp == "all" and r["status"] != "holds":
            devs.append((r, exp))
        elif exp == "none" and r["status"] == "holds":
            devs.append((r, exp))
    ctrl, ctrl_orders = [], []
    if CONTROL in raw:
        for it in items:
            r = raw[CONTROL].get(it["item"])
            if r is None:
                ctrl.append((it, "not-run", it["q1"]["verdict"]))
                continue
            if r["status"] != it["q1"]["verdict"]:
                ctrl.append((it, r["status"], it["q1"]["verdict"]))
            for o in ("ab", "ba"):
                q = it["q1"]["orders"].get(o)
                mine = r["orders"][o]["verdict"]
                if q != mine:
                    ctrl_orders.append((it, o, mine, r["order_status"][o], q))
    alt = meta.get("inputs_file")          # set only by --inputs
    classes = meta.get("classes") or CLASSES
    expectation = meta.get("expectation") or EXPECTATION
    if alt:
        inputs_line = (f"- Inputs: `{alt}` (sha256 `{meta.get('inputs_sha256')}`), classes "
                       f"{', '.join(classes)}; per-class limit "
                       f"{meta.get('per_class') or 'none'}; {len(items)} items (one per class, "
                       f"corpus and norm_key)")
    else:
        inputs_line = (f"- Inputs: `{DRAWN}` (sha256 `{meta.get('drawn_sha256')}`), classes "
                       f"{', '.join(CLASSES)}; class A out of scope; per-class limit "
                       f"{meta.get('per_class') or 'none'}; {len(items)} items")
    L = ["# Fix replay of the GEOS fixes #1601 and #1615 on the Q1 inputs", ""]
    L += [f"- Command: `{meta.get('command')}`",
          f"- Start {meta.get('start')}, end {meta.get('end')}; exit code {meta.get('exit_code')}",
          f"- Output folder: `{out}`",
          inputs_line,
          f"- Rule code: `{LEDGER}` unchanged (SHA256SUMS check: "
          f"{(meta.get('ledger_check') or {}).get('ok')}, {(meta.get('ledger_check') or {}).get('files')} "
          f"files, mismatches {(meta.get('ledger_check') or {}).get('mismatch')}); X `{XDIR}`",
          f"- Driver code: `{HERE}` (sha256 fixreplay.py `{meta.get('driver_sha256')}`, "
          f"replay_eval.py `{meta.get('eval_sha256')}`)",
          "- Every rule step runs on the image under test: the ledger targets pinned, before "
          "and fix all point at the one throwaway server of that image. Statuses: holds, "
          "does-not-hold, crash (a rule error from a server crash in a step where the rule "
          "expects none; never for Crash1594), rule-error; both argument orders, combined "
          "holds > crash > rule-error > does-not-hold. Server flags as Q1 (fsync, "
          "synchronous_commit and full_page_writes off); the rule setup is followed by a "
          "CHECKPOINT so that a crash cannot undo it, and the rule functions are checked "
          "before and after every item.", ""]
    ic = Counter((it["class"], it["source"], it["pool"]) for it in items)
    L += ["## Inputs per class and source", "", "| class | source | pool | items |", "|---|---|---|---|"]
    L += [f"| {c} | {s} | {p} | {n} |" for (c, s, p), n in
          sorted(ic.items(), key=lambda x: (CLASSES.index(x[0][0]), x[0]))]
    L += ["", "## Expectation (EXPECTATION.txt, written before the run)", "", expectation, ""]
    L += ["## Status per class and image", "",
          "Cells: holds / does-not-hold / crash / rule-error of n (not-run when > 0); "
          "expectation in brackets.", "",
          "| class | " + " | ".join(run_labels) + " |",
          "|---|" + "---|" * len(run_labels)]
    for c in classes:
        cells = []
        for lab in run_labels:
            k = cnt[(c, lab)]
            n = sum(k.values())
            if not n:
                cells.append("-")
                continue
            cell = " / ".join(str(k[s]) for s in STATUSES) + f" of {n}"
            if k["not-run"]:
                cell += f", not-run {k['not-run']}"
            exp = EXPECT[c][lab]
            ok = (k["holds"] == n) if exp == "all" else (k["holds"] == 0 and not k["not-run"])
            cells.append(f"{cell} [{'all' if exp == 'all' else 'none'}: "
                         f"{'as expected' if ok else 'DEVIATES'}]")
        L.append(f"| {c} | " + " | ".join(cells) + " |")
    L += ["", f"## Deviations from the expectation ({len(devs)})", ""]
    if devs:
        L += [f"- {r['class']} {r['source']}/{r['pool']} {r['item']} `{r['input_id']}` on "
              f"{r['image']}: {r['status']} (ab {r['status_ab']}, ba {r['status_ba']}); expected "
              f"{'holds' if e == 'all' else 'not holds'}" for r, e in devs]
    else:
        L.append("None.")
    if alt:
        by_item = defaultdict(dict)
        for r in rows:
            by_item[r["item"]][r["image"]] = r
        dev_items = list(dict.fromkeys(r["item"] for r, _ in devs))
        L += ["", f"## Deviating items with their status on every image ({len(dev_items)})", "",
              "Per image: combined status (order ab, order ba).", ""]
        if dev_items:
            L += ["| item | class | corpus | pool | input_id | " + " | ".join(run_labels) + " |",
                  "|---|---|---|---|---|" + "---|" * len(run_labels)]
            for k in dev_items:
                f = next(iter(by_item[k].values()))
                L.append(f"| {k.replace('|', chr(92) + '|')} | {f['class']} | {f['source']} | {f['pool']} | "
                         f"`{f['input_id']}` | " + " | ".join(
                             f"{by_item[k][lab]['status']} ({by_item[k][lab]['status_ab']}, "
                             f"{by_item[k][lab]['status_ba']})" if lab in by_item[k] else "-"
                             for lab in run_labels) + " |")
        else:
            L.append("None.")
    L += ["", f"## Control: {CONTROL} against the Q1 record", "",
          "Q1 ran the same rules on the pinned image (PostgreSQL 18, PostGIS 3.6.4, "
          "GEOS 3.14.1); the Q1 record is the reach verdict combined over records "
          + ("(the input list's `q1` field, from the reach records as the draw reads them) and "
             "the per-order verdicts." if alt else
             "(drawn.jsonl `verdicts`) and the per-order verdicts (`rule_result`)."), ""]
    if CONTROL not in raw:
        L.append(f"{CONTROL} did not run.")
    else:
        L.append(f"- Combined status differs from the Q1 verdict: {len(ctrl)} of {len(items)}")
        L += [f"  - {it['class']} {it['item']} `{it['input_id']}`: {mine} here, Q1 {q}"
              for it, mine, q in ctrl]
        L.append(f"- Per-order verdict differs from Q1 (secondary; the class holds when one "
                 f"order holds): {len(ctrl_orders)}")
        L += [f"  - {it['class']} {it['item']} order {o}: {mine} ({ms}) here, Q1 {q}"
              for it, o, mine, ms, q in ctrl_orders]
    L += ["", "## Images", ""]
    for r in recs:
        ii, vb, va = r.get("image_info") or {}, r.get("verify_before") or {}, \
            r.get("verify_after") or {}
        L += [f"### {r['label']}", "",
              f"- Image `{r['image']}`, id `{ii.get('id')}`, repo digests {ii.get('repo_digests')}, "
              f"created {ii.get('created')}, label tavs.geos.commit "
              f"{(ii.get('labels') or {}).get('tavs.geos.commit')}, base "
              f"{(ii.get('labels') or {}).get('tavs.geos.base')}",
              f"- Container `{r.get('container')}` (image id `{r.get('container_image_id')}`), "
              f"start {r['start']}, end {r.get('end')}, cleanup {r.get('cleanup')}",
              f"- Verified before: {vb.get('ok')} (marker {vb.get('marker_commit')}; problems "
              f"{vb.get('problems')}); after: {va.get('ok')} (marker {va.get('marker_commit')}; "
              f"problems {va.get('problems')}); server state after the rules "
              f"`{r.get('server_state_after')}`",
              f"- postgis_full_version: `{vb.get('postgis_full_version')}`",
              f"- Backend maps {vb.get('mapped_geos_files')}; sha256 {vb.get('sha256')}",
              f"- Runner exit {r.get('runner_exit')}, {r.get('items_done')} items, "
              f"{r.get('runner_seconds')} s; log `{r.get('runner_log')}`"]
        rr = raw.get(r["label"], {})
        ev = [k for k, x in rr.items() if x.get("setup_events")]
        bad = [k for k, x in rr.items() if x.get("functions_ok_after") is False]
        L.append(f"- Rule functions lost and setup redone (item evaluated again): {len(ev)} "
                 f"items{' ' + str(ev) if ev else ''}; functions still missing after the item: "
                 f"{len(bad)}{' ' + str(bad) if bad else ''}")
        if r.get("skipped"):
            L.append(f"- Skipped: {r['skipped']}")
        if r.get("exception"):
            L.append(f"- Exception: {r['exception']}")
        L.append("")
    (out / "summary.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    return {"deviations": len(devs), "control_disagreements": len(ctrl)}


# --- main --------------------------------------------------------------------------------------

def cmd_run(a) -> int:
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "raw").mkdir(exist_ok=True)
    (out / "logs").mkdir(exist_ok=True)
    meta = {"command": " ".join([sys.executable, "-I"] + sys.argv), "start": now(),
            "per_class": a.per_class, "drawn_sha256": sha256_file(DRAWN),
            "driver_sha256": sha256_file(HERE / "fixreplay.py"),
            "eval_sha256": sha256_file(HERE / "replay_eval.py"), "pid": os.getpid()}
    expectation = EXPECTATION
    if a.inputs:
        src = Path(a.inputs)
        classes = [c for c in (a.classes.split(",") if a.classes else CLASSES)
                   if any(d["class"] == c for d in read_jsonl(src))]
        unknown = [c for c in (a.classes.split(",") if a.classes else []) if c not in CLASSES]
        if unknown or not classes:
            log(out, f"--classes: unknown {unknown} or no class of the list selected")
            return 1
        open_ = [c for c in classes if c not in FIXED_CLASSES]
        expectation = EXPECTATION if open_ else EXPECTATION_FIXED
        meta.update(inputs_file=str(src), inputs_sha256=sha256_file(src), classes=classes,
                    expectation=expectation)
    ex = out / "EXPECTATION.txt"
    if ex.exists() and ex.read_text(encoding="utf-8").strip() != expectation:
        log(out, "EXPECTATION.txt exists with other text; not overwritten")
        return 1
    if not ex.exists():
        ex.write_text(expectation + "\n", encoding="utf-8")
    code = 0
    try:
        meta["ledger_check"] = ledger_check()
        if not meta["ledger_check"]["ok"]:
            log(out, f"ledger checksums differ: {meta['ledger_check']['mismatch']}")
            code = 1
            return code
        items = build_inputs_from(out, Path(a.inputs), meta["classes"], a.per_class) \
            if a.inputs else build_inputs(out, a.per_class)
        log(out, f"start pid {os.getpid()}: {len(items)} items, targets {a.targets or 'all'}")
        want = [t for t in TARGETS if not a.targets or t[0] in a.targets.split(",")]
        recs = []
        for lab, img, pre in want:
            log(out, f"[{lab}] start {img}")
            rec = run_target(lab, img, pre, out, len(items))
            recs.append(rec)
            (out / "targets.json").write_text(json.dumps(recs, indent=1, default=str),
                                              encoding="utf-8")
            if (out / "STOP").exists():
                log(out, "STOP file found")
                code = code or 1
                break
        for r in recs:
            vb, va = r.get("verify_before") or {}, r.get("verify_after") or {}
            if not vb.get("ok") or not va.get("ok"):
                code = 3
        if code == 0 and any(r.get("exception") or r.get("runner_exit") != 0
                             or r.get("items_done") != len(items) for r in recs):
            code = 1
        if len(recs) != len(want):
            code = code or 1
    except Exception as exc:  # noqa: BLE001
        log(out, f"exception: {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
        code = 1
    finally:
        left = sh(["docker", "ps", "-a", "--filter", f"label={LABEL}", "--format",
                   "{{.Names}}"]).stdout.split()
        mine = [n for n in left if n.endswith(f"-{os.getpid()}")]
        for n in mine:
            sh(["docker", "rm", "-f", n])
        meta["leftover_containers_removed"] = mine
        meta["end"] = now()
        meta["exit_code"] = code
        (out / "run.json").write_text(json.dumps(meta, indent=1, default=str), encoding="utf-8")
        try:
            s = report(out, meta)
            log(out, f"report: {s}; exit {code}")
        except Exception as exc:  # noqa: BLE001
            log(out, f"report failed: {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
            code = code or 1
    return code


def cmd_report(a) -> int:
    out = Path(a.out)
    meta = json.loads((out / "run.json").read_text(encoding="utf-8"))
    print(report(out, meta))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "report"])
    ap.add_argument("--out", required=True)
    ap.add_argument("--per-class", type=int, default=None)
    ap.add_argument("--targets", default="", help="comma-separated labels (default: all four)")
    ap.add_argument("--inputs", default=None,
                    help="JSONL list in the inputs.jsonl format (default: the Q1 draw)")
    ap.add_argument("--classes", default="",
                    help="with --inputs: comma-separated classes (default: those in the list)")
    a = ap.parse_args(argv)
    return {"run": cmd_run, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())

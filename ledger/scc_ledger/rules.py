"""The eight ledger rules (one per defect class), on one ordered input.

Each rule takes (a, b) as stored text (WKT or hex EWKB; both go to PostGIS as
`%s::geometry`) and returns {"verdict": "holds" | "does-not-hold" | "rule-error",
"reason": str, "evidence": {...}}. Conditions are checked in the order written below and the
first false one decides "does-not-hold"; a step that errors (an SQL error, a crash in a
non-crash rule, a timeout) before that decides "rule-error". The runner applies each rule in
both argument orders. Repairs are the SQL functions of remove_empty.sql (scc_remove_empty)
and rules.sql (scc_flatten_nested, scc_split_closed_nonsimple).

Rule A (crash, pinned + before-fix + fix images). RelateNG calls: ST_Relate(x,y) (matrix),
  ST_Relate(x,y,p) for X's 13 REL_PATTERNS, ST_Intersects, ST_Disjoint, ST_Touches,
  ST_Contains, ST_Covers, ST_CoveredBy, ST_Within. Mode "bare": (a,b) only. Mode "wrapped":
  also (ST_ForceCollection(a),b) and (a,ST_ForceCollection(b)), X's crash-probe forms
  (tavs.triage.crash_probes). A call is a witness when it crashes on pinned and on
  before-fix and returns a value on fix; a fix result without a value that is not a crash
  (timeout, connection failure, error) makes the call "unresolved". Holds when some call is a
  witness; otherwise rule-error when some call is unresolved (listed); otherwise does not
  hold. Screening: the calls of the mode not yet in the order's cache in one statement on
  pinned; when that statement neither crashes nor errors, none of them crashed. Otherwise each
  of them is examined alone in a fresh session, in the order fix -> pinned -> before-fix (a
  crash on fix rules the call out without further calls; before-fix only after a pinned
  crash); the first witness ends the search. One cache per argument order is shared by the
  bare and the wrapped evaluation (run_rule). SCC_A_BUDGET (default 0 = none) caps the calls
  examined per order and mode; past it the result is rule-error with undecided=True.
Crash1594. ST_Relate(a,b) crashes on pinned; it crashes on fix; ST_Relate(
  scc_remove_empty(a), scc_remove_empty(b)) returns a value on pinned (a crash there: does
  not hold; any other failure: rule-error with the message). One call per session.
B. For P in Contains, Covers, CoveredBy (prepared first argument, X's R3 shape (b)) and
  Within (prepared second argument, X's shape (c) with X's primer list): the prepared calls
  [2] and [3] are compared with the lone call ST_P(a,b). Holds for P when: prepared and lone
  disagree; on (scc_remove_empty(a), scc_remove_empty(b)) they agree; the lone answer is the
  same before and after removal.
V1. ST_Relate(a,b) differs from ST_Relate(scc_remove_empty(a), scc_remove_empty(b)), and
  forms.v1_witnesses finds, in a or b, an empty member whose dimension exceeds that of every
  non-empty member of its collection. Evidence also holds the matrix with empty members
  removed from a only and from b only (no effect on the verdict).
O1. M(a,b) != transpose(M(b,a)); exactly one order passes the gate (scc_gate_req(first) OR
  scc_gate_mixed(second), defined in rules.sql); in the order that does not pass, a point
  outside both envelopes collected into the first argument makes that order pass the gate,
  and that order's matrix with the point's cell (IE) masked equals the noded order's matrix
  in the same frame.
O2. a has a line part (ST_CollectionExtract(a,2) not empty); b is a collection (Multi* or
  GeometryCollection) with point and line parts; M(a,b) has IE = F; the midpoint of some
  segment of a's line parts has ST_Distance > 0 to b; M(a,b) = transpose(M(b,a)). A hold
  stands only when exact rational arithmetic confirms a midpoint off b (the chosen float
  witness first, then every other segment midpoint of a's LineString parts); otherwise
  does-not-hold, "float witness not confirmed exactly", float evidence kept.
N2. a or b is a GeometryCollection whose only member is a collection (forms.nested_one_member,
  which sees empty members); replacing it by scc_flatten_nested changes ST_Relate(a,b).
N1. a holds a closed LineString that is not simple (scc_n_closed_nonsimple(a) > 0); for some
  d in 1, 2, 4, ..., 1024: ST_DFullyWithin(a,b,d) is false and
  ST_DFullyWithin(scc_split_closed_nonsimple(a),b,d) is true.
"""
from __future__ import annotations

import os
import sys
from fractions import Fraction

import shapely

from . import db, forms
from .db import Session, StepError

X = os.environ.get("SCC_X", "/x")
if X not in sys.path:
    sys.path.insert(0, X)
from tavs.rules import PRIMERS, REL_PATTERNS  # noqa: E402  (X, read-only)

RULES = ["A", "Crash1594", "B", "V1", "O1", "O2", "N2", "N1"]
A_PREDS = ["Intersects", "Disjoint", "Touches", "Contains", "Covers", "CoveredBy", "Within"]
B_SHAPE = {"Contains": "b", "Covers": "b", "CoveredBy": "b", "Within": "c"}
DISTANCES = [2 ** k for k in range(11)]
# Rule A search budget: calls examined one by one (fix, pinned, before-fix) per order and mode
# before giving up without a witness ("undecided", reported as rule-error with
# undecided=True). No budget by default; 0 = no budget.
A_BUDGET = int(os.environ.get("SCC_A_BUDGET", "0")) or 10 ** 9
G = "%(a)s::geometry"


def res(verdict, reason, **ev):
    return {"verdict": verdict, "reason": reason, "evidence": ev}


def err(e: StepError, **ev):
    return res("rule-error", f"step {e.step} failed: {e.kind}", error=e.as_dict(), **ev)


# --- A -------------------------------------------------------------------------------------------

def a_calls(wrapped: bool) -> list[dict]:
    forms_ = [("bare", "a", "b")]
    if wrapped:
        forms_ += [("wrap1", "ST_ForceCollection(a)", "b"), ("wrap2", "a", "ST_ForceCollection(b)")]
    out = []
    for w, x, y in forms_:
        out.append({"id": f"{w}:matrix", "sql": f"ST_Relate({x},{y})"})
        for i, p in enumerate(REL_PATTERNS):
            out.append({"id": f"{w}:pat{i}", "sql": f"ST_Relate({x},{y},'{p}')"})
        for p in A_PREDS:
            out.append({"id": f"{w}:{p}", "sql": f"ST_{p}({x},{y})"})
    return out


def _a_stmt(exprs: list[str]) -> str:
    cols = ", ".join(f"({e})::text" for e in exprs)
    return f"WITH g AS (SELECT %(a)s::geometry a, %(b)s::geometry b) SELECT {cols} FROM g"


def _a_one(tgt: str, sql: str, p: dict) -> dict:
    """One rule-A call alone in a fresh session on one image."""
    q = db.call(tgt, _a_stmt([sql]), p)
    return {"crash": q["crash"], "error": q["error"],
            "value": q["value"][0] if q["ok"] else None,
            "message": None if q["ok"] else q["message"]}


def _a_status(e: dict) -> str:
    """witness | unresolved | ruled-out, from one call's image results (fix, pinned, before)."""
    f = e["fix"]
    if f["crash"]:
        return "ruled-out"
    if f["error"] is not None:  # timeout, connection failure or error without a value
        return "unresolved"
    if e["pinned"]["crash"] and e.get("before", {}).get("crash"):
        return "witness"
    return "ruled-out"


def rule_a(a: str, b: str, wrapped: bool, cache: dict | None = None) -> dict:
    """cache: per-order dict shared between the bare and wrapped evaluation (run_rule)."""
    cache = {} if cache is None else cache
    calls = a_calls(wrapped)
    p = {"a": a, "b": b}
    todo = [c for c in calls if c["id"] not in cache]
    screen = None
    if todo:
        r = db.call("pinned", _a_stmt([c["sql"] for c in todo]), p)
        screen = {"ok": r["ok"], "crash": r["crash"], "error": r["error"],
                  "message": r["message"], "calls": len(todo)}
        if r["ok"]:
            for c, v in zip(todo, r["value"]):
                cache[c["id"]] = {"pinned": {"crash": False, "value": v}, "status": "ruled-out"}
    # Screen crashed or erred: every call it covered needs examination, each alone in a
    # fresh session, in the order fix -> pinned -> before-fix; a crash on fix rules it out.

    def ev_calls():
        return {k["id"]: cache[k["id"]] for k in calls if k["id"] in cache}

    examined = 0
    for c in calls:
        e = cache.get(c["id"])
        if e is None:
            if examined >= A_BUDGET:
                return res("rule-error", f"undecided: budget ({A_BUDGET} calls examined "
                           "without a witness) exhausted", undecided=True, screen=screen,
                           calls=ev_calls())
            examined += 1
            e = cache[c["id"]] = {"fix": _a_one("fix", c["sql"], p)}
            if not e["fix"]["crash"]:
                e["pinned"] = _a_one("pinned", c["sql"], p)
                if e["pinned"]["crash"]:
                    e["before"] = _a_one("before", c["sql"], p)
            e["status"] = _a_status(e)
        if e["status"] == "witness":
            return res("holds", f"{c['id']} crashes on pinned and before-fix, not on fix",
                       witness=c["id"], screen=screen, calls=ev_calls())
    calls_ev = ev_calls()
    unresolved = [c["id"] for c in calls if cache[c["id"]]["status"] == "unresolved"]
    if unresolved:
        return res("rule-error", "no witness; fix result without a value for "
                   f"{len(unresolved)} call(s)", screen=screen, calls=calls_ev,
                   unresolved=unresolved)
    pin_crash = [c for c in calls if (cache[c["id"]].get("pinned") or {}).get("crash")]
    timeouts = [c["id"] for c in calls if (cache[c["id"]].get("pinned") or {}).get("error")
                == "QueryCanceled"]
    if not pin_crash and timeouts:
        return res("rule-error", "no crash on pinned, but calls timed out", screen=screen,
                   calls=calls_ev, timeouts=timeouts)
    fix_crash = [c for c in calls if (cache[c["id"]].get("fix") or {}).get("crash")]
    if not pin_crash and not fix_crash:
        return res("does-not-hold", "no RelateNG call crashes on pinned", screen=screen,
                   calls=calls_ev)
    return res("does-not-hold", "no call crashes on pinned and before-fix without crashing "
               "on fix", screen=screen, calls=calls_ev)


# --- Crash1594 -----------------------------------------------------------------------------------

def rule_crash1594(a: str, b: str) -> dict:
    p = {"a": a, "b": b}
    m = "SELECT ST_Relate(%(a)s::geometry, %(b)s::geometry)"
    ev = {}
    r = db.call("pinned", m, p)
    ev["pinned"] = {k: r[k] for k in ("crash", "error", "value")}
    if not r["crash"]:
        return res("does-not-hold", "matrix does not crash on pinned", **ev)
    r = db.call("fix", m, p)
    ev["fix"] = {k: r[k] for k in ("crash", "error", "value")}
    if not r["crash"]:
        return res("does-not-hold", "matrix does not crash on fix", **ev)
    r = db.call("pinned", "SELECT ST_Relate(scc_remove_empty(%(a)s::geometry), "
                          "scc_remove_empty(%(b)s::geometry))", p)
    ev["pinned_removed"] = {k: r[k] for k in ("crash", "error", "value", "message")}
    if r["crash"]:
        return res("does-not-hold", "matrix still crashes after removing empty members", **ev)
    if not r["ok"]:
        return res("rule-error", f"matrix after removing empty members returned no value "
                   f"({r['error']}): {r['message']}", **ev)
    return res("holds", "matrix crashes on pinned and fix, not after removing empty members",
               **ev)


# --- B -------------------------------------------------------------------------------------------

def _primer(s: Session, x: str) -> str | None:
    for f in PRIMERS:
        if s.one(f"SELECT ST_AsEWKB({f}(%(x)s::geometry)) <> ST_AsEWKB(%(x)s::geometry)",
                 {"x": x}, step=f"primer {f}")[0]:
            return f
    return None


def _b_answers(s: Session, x: str, y: str, pred: str, tag: str) -> dict:
    lone = s.one(f"SELECT ST_{pred}(%(x)s::geometry, %(y)s::geometry)", {"x": x, "y": y},
                 step=f"{tag} lone {pred}")[0]
    if B_SHAPE[pred] == "b":
        sql = (f"SELECT array_agg(ST_{pred}(%(x)s::geometry, g) ORDER BY o) FROM "
               f"unnest(ARRAY[%(y)s::geometry, %(y)s::geometry, %(y)s::geometry]) "
               f"WITH ORDINALITY t(g, o)")
        primer = None
    else:
        primer = _primer(s, x)
        if primer is None:
            raise StepError(f"{tag} prepared {pred}", "no-primer",
                            f"no primer in {PRIMERS} changes the bytes of the first argument")
        sql = (f"SELECT array_agg(ST_{pred}(g, %(y)s::geometry) ORDER BY o) FROM "
               f"unnest(ARRAY[{primer}(%(x)s::geometry), %(x)s::geometry, %(x)s::geometry]) "
               f"WITH ORDINALITY t(g, o)")
    arr = s.one(sql, {"x": x, "y": y}, step=f"{tag} prepared {pred}")[0]
    return {"lone": lone, "calls": list(arr), "primer": primer,
            "agree": all(arr[k] == lone for k in (1, 2))}


def rule_b(a: str, b: str) -> dict:
    per, errors = {}, []
    with Session() as s:
        try:
            ra, rb = s.one("SELECT encode(ST_AsEWKB(scc_remove_empty(%(a)s::geometry)),'hex'), "
                           "encode(ST_AsEWKB(scc_remove_empty(%(b)s::geometry)),'hex')",
                           {"a": a, "b": b}, step="remove empty")
        except StepError as e:
            return err(e)
        for pred in B_SHAPE:
            try:
                before = _b_answers(s, a, b, pred, "before")
                d = {"before": before}
                per[pred] = d
                if before["agree"]:
                    d["holds"], d["why"] = False, "prepared and lone agree"
                    continue
                after = _b_answers(s, ra, rb, pred, "after")
                d["after"] = after
                if not after["agree"]:
                    d["holds"], d["why"] = False, "still disagree after removing empty members"
                elif after["lone"] != before["lone"]:
                    d["holds"], d["why"] = False, "lone answer changes with removal"
                else:
                    d["holds"], d["why"] = True, "all three conditions hold"
            except StepError as e:
                per[pred] = {"error": e.as_dict()}
                errors.append(pred)
    held = [p for p, d in per.items() if d.get("holds")]
    if held:
        return res("holds", f"holds for {','.join(held)}", per_predicate=per)
    if errors:
        return res("rule-error", f"steps failed for {','.join(errors)}", per_predicate=per)
    return res("does-not-hold", "no predicate meets the three conditions", per_predicate=per)


# --- V1 ------------------------------------------------------------------------------------------

def rule_v1(a: str, b: str, fmt: str) -> dict:
    with Session() as s:
        try:
            m, m2 = s.one("SELECT ST_Relate(%(a)s::geometry, %(b)s::geometry), ST_Relate("
                          "scc_remove_empty(%(a)s::geometry), scc_remove_empty(%(b)s::geometry))",
                          {"a": a, "b": b}, step="matrices")
        except StepError as e:
            return err(e)
        # evidence only (no effect on the verdict): removal from one argument at a time
        try:
            ma, mb = s.one("SELECT ST_Relate(scc_remove_empty(%(a)s::geometry), %(b)s::geometry), "
                           "ST_Relate(%(a)s::geometry, scc_remove_empty(%(b)s::geometry))",
                           {"a": a, "b": b}, step="one-sided matrices")
            one = {"matrix_removed_a_only": ma, "matrix_removed_b_only": mb}
        except StepError as e:
            one = {"matrix_removed_a_only": None, "matrix_removed_b_only": None,
                   "one_sided_error": e.as_dict()}
    if m == m2:
        return res("does-not-hold", "matrix unchanged by removing empty members", matrix=m,
                   matrix_removed=m2, **one)
    w = {"a": forms.v1_witnesses(forms.parse(a, fmt)), "b": forms.v1_witnesses(forms.parse(b, fmt))}
    if not (w["a"] or w["b"]):
        return res("does-not-hold", "no removed empty member of higher dimension than the "
                   "non-empty members of its collection", matrix=m, matrix_removed=m2,
                   witnesses=w, **one)
    vac = all(x["vacuous"] for x in w["a"] + w["b"])
    return res("holds", "matrix changes with removal; dimension witness"
               + (" (vacuous only: collection without non-empty members)" if vac else ""),
               matrix=m, matrix_removed=m2, witnesses=w, vacuous_only=vac, **one)


# --- O1 ------------------------------------------------------------------------------------------

def _eq_masked(m1: str, m2: str, mask: int) -> bool:
    return len(m1) == 9 and len(m2) == 9 and all(m1[i] == m2[i] for i in range(9) if i != mask)


def rule_o1(a: str, b: str) -> dict:
    p = {"a": a, "b": b}
    with Session() as s:
        try:
            mab, mba_t = s.one("SELECT ST_Relate(%(a)s::geometry, %(b)s::geometry), "
                               "scc_tr(ST_Relate(%(b)s::geometry, %(a)s::geometry))", p,
                               step="matrices")
            if mab == mba_t:
                return res("does-not-hold", "M(a,b) equals the transpose of M(b,a)",
                           m_ab=mab, m_ba_t=mba_t)
            gab, gba = s.one("SELECT scc_gate_req(%(a)s::geometry) OR scc_gate_mixed(%(b)s::geometry), "
                             "scc_gate_req(%(b)s::geometry) OR scc_gate_mixed(%(a)s::geometry)", p,
                             step="gate")
            ev = {"m_ab": mab, "m_ba_t": mba_t, "gate_ab": gab, "gate_ba": gba}
            if gab == gba:
                return res("does-not-hold", "both or neither order pass the gate", **ev)
            # un-noded order (x, y); ref = noded order's matrix in the (x, y) frame
            if gab:
                x, y, ref, frame = b, a, s.one("SELECT scc_tr(%(m)s)", {"m": mab})[0], "ba"
            else:
                x, y, ref, frame = a, b, mba_t, "ab"
            pt = s.one(
                "WITH e AS (SELECT greatest(ST_XMax(%(x)s::geometry), ST_XMax(%(y)s::geometry)) xm, "
                "greatest(ST_YMax(%(x)s::geometry), ST_YMax(%(y)s::geometry)) ym) "
                "SELECT CASE WHEN xm IS NULL OR xm < 1e7 THEN 1e7 ELSE ceil(xm) + 1e7 END, "
                "CASE WHEN ym IS NULL OR ym < 1e7 THEN 1e7 ELSE ceil(ym) + 1e7 END FROM e",
                {"x": x, "y": y}, step="far point")
            q = {"x": x, "y": y, "px": float(pt[0]), "py": float(pt[1])}
            col = ("ST_Collect(ST_Force2D(%(x)s::geometry), ST_Force2D(ST_SetSRID("
                   "ST_MakePoint(%(px)s, %(py)s), ST_SRID(%(x)s::geometry))))")
            fgate, forced = s.one(f"SELECT scc_gate_req({col}) OR scc_gate_mixed(%(y)s::geometry), "
                                  f"ST_Relate({col}, %(y)s::geometry)", q, step="forced")
        except StepError as e:
            return err(e)
    ev.update(unnoded_order=frame, point=[q["px"], q["py"]], forced_gate=fgate, forced=forced,
              noded_in_frame=ref, masked_cell=2)
    if not fgate:
        return res("does-not-hold", "collecting the far point does not force noding", **ev)
    if not _eq_masked(forced, ref, 2):
        return res("does-not-hold", "forced matrix (IE masked) differs from the noded order's",
                   **ev)
    return res("holds", "asymmetric; one order noded; forced order equals it with IE masked",
               **ev)


# --- O2 ------------------------------------------------------------------------------------------

def rule_o2(a: str, b: str, fmt: str) -> dict:
    p = {"a": a, "b": b}
    with Session() as s:
        try:
            fa, fb = s.one(
                "SELECT NOT ST_IsEmpty(ST_CollectionExtract(%(a)s::geometry, 2)), "
                "ST_GeometryType(%(b)s::geometry) IN ('ST_MultiPoint','ST_MultiLineString',"
                "'ST_MultiPolygon','ST_GeometryCollection') "
                "AND NOT ST_IsEmpty(ST_CollectionExtract(%(b)s::geometry, 1)) "
                "AND NOT ST_IsEmpty(ST_CollectionExtract(%(b)s::geometry, 2))", p, step="form")
            if not fa:
                return res("does-not-hold", "a has no line part")
            if not fb:
                return res("does-not-hold", "b is not a collection holding points and lines")
            m = s.one("SELECT ST_Relate(%(a)s::geometry, %(b)s::geometry)", p, step="matrix")[0]
            if m[2] != "F":
                return res("does-not-hold", "IE is not F", m_ab=m)
            w = s.one(
                "WITH s AS (SELECT ST_StartPoint(d.geom) p, ST_EndPoint(d.geom) q, d.path "
                "FROM ST_DumpSegments(ST_CollectionExtract(%(a)s::geometry, 2)) d), "
                "m AS (SELECT path, (ST_X(p)+ST_X(q))/2 mx, (ST_Y(p)+ST_Y(q))/2 my, "
                "ST_X(p) x1, ST_Y(p) y1, ST_X(q) x2, ST_Y(q) y2 FROM s), "
                "d AS (SELECT m.*, ST_Distance(ST_SetSRID(ST_MakePoint(mx, my), "
                "ST_SRID(%(b)s::geometry)), %(b)s::geometry) dist FROM m) "
                "SELECT count(*), count(*) FILTER (WHERE dist > 0), "
                "(SELECT json_build_array(x1, y1, x2, y2, mx, my, dist) FROM d "
                " ORDER BY dist DESC, path LIMIT 1) FROM d", p, step="midpoints")
            ev = {"m_ab": m, "segments": w[0], "segments_dist_gt0": w[1], "witness": w[2]}
            if not w[1]:
                return res("does-not-hold", "no segment midpoint of a is away from b", **ev)
            mba_t = s.one("SELECT scc_tr(ST_Relate(%(b)s::geometry, %(a)s::geometry))", p,
                          step="matrix ba")[0]
            ev["m_ba_t"] = mba_t
        except StepError as e:
            return err(e)
    if mba_t != m:
        return res("does-not-hold", "M(a,b) differs from the transpose of M(b,a)", **ev)
    ev["exact"] = o2_exact_witness(a, b, fmt, w[2])
    if not ev["exact"]["confirmed"]:
        return res("does-not-hold", "float witness not confirmed exactly", **ev)
    return res("holds", "IE = F with a midpoint of a at distance > 0 from b; symmetric", **ev)


# --- O2 exact recheck (rational arithmetic; also used by validate.o2_exact) -------------------

def _on_segment(p, s, t) -> bool:
    (px, py), (sx, sy), (tx, ty) = p, s, t
    if (tx - sx) * (py - sy) - (ty - sy) * (px - sx) != 0:
        return False
    return min(sx, tx) <= px <= max(sx, tx) and min(sy, ty) <= py <= max(sy, ty)


def _ring_contains_or_touches(p, ring) -> tuple[bool, bool]:
    """(inside or on boundary, on boundary) for a closed ring, exact even-odd test."""
    px, py = p
    inside = False
    for i in range(len(ring) - 1):
        s, t = ring[i], ring[i + 1]
        if _on_segment(p, s, t):
            return True, True
        (sx, sy), (tx, ty) = s, t
        if (sy > py) != (ty > py):
            xi = sx + (py - sy) * (tx - sx) / (ty - sy)
            if px < xi:
                inside = not inside
    return inside, False


def _fr(c):
    return [(Fraction(float(x)), Fraction(float(y))) for x, y in c]


def exact_on(p, g) -> bool:
    """Exact: does point p (Fractions) lie on geometry g (Shapely; coordinates as Fractions)?"""
    for x in forms.atoms(g):
        if x.is_empty:
            continue
        t = x.geom_type
        if t == "Point":
            if _fr(shapely.get_coordinates(x))[0] == p:
                return True
        elif t in ("LineString", "LinearRing"):
            c = _fr(shapely.get_coordinates(x))
            if any(_on_segment(p, c[i], c[i + 1]) for i in range(len(c) - 1)):
                return True
        elif t == "Polygon":
            ins, _ = _ring_contains_or_touches(p, _fr(shapely.get_coordinates(x.exterior)))
            if not ins:
                continue
            in_hole = False
            for h in x.interiors:
                hi, hb = _ring_contains_or_touches(p, _fr(shapely.get_coordinates(h)))
                if hb:
                    return True
                if hi:
                    in_hole = True
                    break
            if not in_hole:
                return True
    return False


def o2_exact_witness(a: str, b: str, fmt: str, witness: list) -> dict:
    """Is a segment midpoint of a exactly off b? The float witness [x1,y1,x2,y2,mx,my,dist]
    first, then every other segment midpoint of a's LineString parts, in part and vertex order."""
    g = forms.parse(b, fmt)
    x1, y1, x2, y2 = (Fraction(float(v)) for v in witness[:4])
    mid = ((x1 + x2) / 2, (y1 + y2) / 2)
    out = {"chosen_midpoint": [str(mid[0]), str(mid[1])], "chosen_on_b": exact_on(mid, g),
           "confirmed": False, "confirmed_by": None, "others_tried": 0}
    if not out["chosen_on_b"]:
        out.update(confirmed=True, confirmed_by="chosen")
        return out
    k = 0
    for part in forms.atoms(forms.parse(a, fmt)):
        if part.geom_type != "LineString" or part.is_empty:
            continue
        c = _fr(shapely.get_coordinates(part))
        for i in range(len(c) - 1):
            m = ((c[i][0] + c[i + 1][0]) / 2, (c[i][1] + c[i + 1][1]) / 2)
            if m == mid:
                continue
            k += 1
            if not exact_on(m, g):
                out.update(confirmed=True, others_tried=k,
                           confirmed_by={"midpoint": [str(m[0]), str(m[1])],
                                         "segment": [[str(v) for v in c[i]],
                                                     [str(v) for v in c[i + 1]]]})
                return out
    out["others_tried"] = k
    return out


# --- N2 ------------------------------------------------------------------------------------------

def rule_n2(a: str, b: str, fmt: str) -> dict:
    na, nb = (forms.nested_one_member(forms.parse(x, fmt)) for x in (a, b))
    if not (na or nb):
        return res("does-not-hold", "neither argument is a one-member nested collection")
    p = {"a": a, "b": b}
    ev = {"nested_a": na, "nested_b": nb}
    with Session() as s:
        try:
            m = s.one("SELECT ST_Relate(%(a)s::geometry, %(b)s::geometry)", p, step="matrix")[0]
            ev["m"] = m
            changed, unflat = [], []
            for arg, flag in (("a", na), ("b", nb)):
                if not flag:
                    continue
                same, m2 = s.one(
                    f"SELECT ST_AsEWKB(scc_flatten_nested(%({arg})s::geometry)) = "
                    f"ST_AsEWKB(%({arg})s::geometry), ST_Relate("
                    + ("scc_flatten_nested(%(a)s::geometry), %(b)s::geometry)" if arg == "a"
                       else "%(a)s::geometry, scc_flatten_nested(%(b)s::geometry))"),
                    p, step=f"flatten {arg}")
                ev[f"m_flat_{arg}"] = m2
                if same:
                    unflat.append(arg)
                elif m2 != m:
                    changed.append(arg)
        except StepError as e:
            return err(e, **ev)
    if changed:
        return res("holds", f"flattening {','.join(changed)} changes the matrix", **ev)
    if unflat:
        return res("rule-error", f"flatten left {','.join(unflat)} unchanged (members not "
                   "listable in SQL)", **ev)
    return res("does-not-hold", "flattening does not change the matrix", **ev)


# --- N1 ------------------------------------------------------------------------------------------

def rule_n1(a: str, b: str) -> dict:
    p = {"a": a, "b": b, "ds": DISTANCES}
    with Session() as s:
        try:
            n = s.one("SELECT scc_n_closed_nonsimple(%(a)s::geometry)", p, step="form")[0]
            if not n:
                return res("does-not-hold", "a holds no closed non-simple LineString")
            rows = s.conn.execute(
                "SELECT d, ST_DFullyWithin(%(a)s::geometry, %(b)s::geometry, d), "
                "ST_DFullyWithin(scc_split_closed_nonsimple(%(a)s::geometry), %(b)s::geometry, d) "
                "FROM unnest(%(ds)s::float8[]) d ORDER BY d", p).fetchall()
        except StepError as e:
            return err(e)
        except Exception as exc:  # noqa: BLE001
            crash = db.is_crash(exc, s.conn)
            rec = db.wait_ready("pinned") if crash else None
            return res("rule-error", "step dfullywithin failed",
                       error={"step": "dfullywithin", "kind": "crash" if crash else
                              type(exc).__name__, "message": str(exc)[:400],
                              "recovery_s": rec})
    table = [[float(d), f, g] for d, f, g in rows]
    wit = [d for d, f, g in table if f is False and g is True]
    ev = {"closed_nonsimple": n, "dfw": table}
    if wit:
        return res("holds", f"false before, true after the split at d = {wit}", witness_d=wit,
                   **ev)
    return res("does-not-hold", "no distance where the split turns the call true", **ev)


# --- dispatch ------------------------------------------------------------------------------------

def run_rule(rule: str, a: str, b: str, fmt: str, a_cache: dict | None = None) -> dict:
    """One rule on the ordered input (a, b). Rule A returns {"bare": ..., "wrapped": ...};
    its bare and wrapped evaluations share one call cache (a_cache, or a new one per call of
    run_rule, i.e. per argument order), so the wrapped one does not repeat bare calls."""
    try:
        if rule == "A":
            a_cache = {} if a_cache is None else a_cache
            bare = rule_a(a, b, False, a_cache)
            if bare["verdict"] == "holds":
                bev = bare["evidence"]
                wr = res("holds", "implied by the bare result (the wrapped mode adds calls)",
                         witness=bev.get("witness"), implied_by_bare=True,
                         screen=bev.get("screen"), calls=bev.get("calls"))
            else:
                wr = rule_a(a, b, True, a_cache)
            return {"bare": bare, "wrapped": wr}
        if rule == "Crash1594":
            return rule_crash1594(a, b)
        if rule == "B":
            return rule_b(a, b)
        if rule == "V1":
            return rule_v1(a, b, fmt)
        if rule == "O1":
            return rule_o1(a, b)
        if rule == "O2":
            return rule_o2(a, b, fmt)
        if rule == "N2":
            return rule_n2(a, b, fmt)
        if rule == "N1":
            return rule_n1(a, b)
    except Exception as exc:  # noqa: BLE001  (connection loss etc.)
        return res("rule-error", f"harness: {type(exc).__name__}: {str(exc)[:300]}")
    raise ValueError(rule)

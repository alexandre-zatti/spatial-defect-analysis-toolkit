"""Pair-level part of the B rule (steps 3c and 3d) around X's R3 code, used unchanged.

X (the TAVS experiment, package tavs) is mounted read-only at SCC_X and
imported as is: `tavs.triage.eval_pair(target, pair, index_join=True)` is X's own R3 oracle
(a one-pair `batch_join_lane` for the index-join route, then `rules.evaluate`), and
`tavs.db.Target(name, port=5432)` connects to 127.0.0.1, which is the pinned server because the
matcher shares its network namespace. Only the R3 violations for the asked predicate in
orientation "ab" (the query's argument order, a = a1.geom, b = a2.geom) are read.
"""
from __future__ import annotations

import os
import sys

import shapely

from . import pg

X = os.environ.get("SCC_X", "/x")
if X not in sys.path:
    sys.path.insert(0, X)
from tavs import rules as x_rules  # noqa: E402
from tavs.db import Target  # noqa: E402
from tavs.pair import Pair  # noqa: E402
from tavs.rules import tier_of  # noqa: E402
from tavs.triage import eval_pair  # noqa: E402

B_PREDICATES = ("Contains", "Within")
_target: Target | None = None


def target() -> Target:
    global _target
    if _target is None:
        _target = Target("scc-pinned", port=5432)
    return _target


# --- WKT for X's Pair --------------------------------------------------------------------------

def wkt_from_ewkb(conn, hexewkb: str) -> tuple[str | None, str]:
    """Full-precision WKT for X's Pair (X's own pairs were Shapely WKT). The WKT must give
    back the same bytes in PostGIS (ST_GeomFromText) and parse in Shapely (X's coord_stats);
    returns (wkt, how) or (None, reason)."""
    g = shapely.from_wkb(bytes.fromhex(hexewkb))
    cands = [("shapely", shapely.to_wkt(g, rounding_precision=-1, trim=True))]
    pg_wkt = conn.execute("SELECT ST_AsText(%s::geometry, 20)", (hexewkb,)).fetchone()[0]
    cands.append(("postgis20", pg_wkt))
    for how, w in cands:
        same = conn.execute(
            "SELECT ST_AsBinary(ST_GeomFromText(%s)) = ST_AsBinary(%s::geometry)",
            (w, hexewkb)).fetchone()[0]
        if not same:
            continue
        try:
            shapely.from_wkt(w)
        except Exception:  # noqa: BLE001
            continue
        return w, how
    return None, "no WKT gives back the stored bytes"


def hex_of_wkt(conn, wkt: str) -> str:
    return conn.execute("SELECT encode(ST_AsEWKB(ST_GeomFromText(%s)), 'hex')",
                        (wkt,)).fetchone()[0]


# --- R3 on one pair ------------------------------------------------------------------------------

def r3(a_wkt: str, b_wkt: str, pred: str) -> dict:
    """X's R3 on (a, b) for `pred`, orientation ab. Returns {disagree, complete, violations,
    outcomes}. `complete` says the three routes for `pred` ab all produced a value (lone call,
    the prepared route X uses for `pred`, and the index join)."""
    coord = tier_of(a_wkt, b_wkt, "predicate")
    pair = Pair(a=a_wkt, b=b_wkt, coord=coord, kind="predicate", source="scc-match")
    ev = eval_pair(target(), pair, True)
    viol = [v for v in ev.violations
            if v.rule == "R3" and v.function == pred and v.orientation == "ab"]
    shape = "b" if pred in x_rules.PREP_ARG1 else ("c" if pred in x_rules.PREP_ARG2 else None)
    lone_ok = (ev.info.get("lone_index") or {}).get(f"{pred}_ab") is not None
    prep_missing = [o for o in ev.outcomes
                    if (o.stage == f"prep_{shape}_ab" and o.kind == "skipped")
                    or o.stage == f"prep_{shape}_ab:{pred}"]
    index_missing = [o for o in ev.outcomes if o.stage in (f"batch:{pred}:ab", "batch:insert",
                                                           "batch:setup")]
    rel_outcomes = [o for o in ev.outcomes
                    if o.stage in ("lone", f"lone:lone_{pred}_ab", f"prep_{shape}_ab")
                    or o in prep_missing or o in index_missing]
    return {
        "disagree": bool(viol),
        "complete": lone_ok and not prep_missing and not index_missing,
        "coord": coord,
        "violations": [{"sub": v.sub, "paths": v.paths, "tier": v.tier, "raw": v.raw}
                       for v in viol],
        "outcomes": [{"stage": o.stage, "kind": o.kind, "message": o.message[:300]}
                     for o in rel_outcomes],
    }


def pair_rule(conn, a_hex: str, b_hex: str, pred: str) -> dict:
    """Steps 3c and 3d on one pair (already in the query's argument order).

    accepted when: R3 disagrees on (a, b); a or b has an EMPTY member at any nesting level; and
    R3 on (remove_empty(a), remove_empty(b)) is complete and does not disagree."""
    res = {"pred": pred, "accepted": False, "step": None, "reason": None}
    a_wkt, how_a = wkt_from_ewkb(conn, a_hex)
    b_wkt, how_b = wkt_from_ewkb(conn, b_hex)
    res.update(a=a_wkt, b=b_wkt, wkt_from=[how_a, how_b])
    if a_wkt is None or b_wkt is None:
        res.update(step="3c", reason=f"no exact WKT for the pair ({how_a}; {how_b})")
        return res
    before = r3(a_wkt, b_wkt, pred)
    res["r3_before"] = before
    if not before["disagree"]:
        res.update(step="3c", reason="R3 does not disagree")
        return res
    has_empty = conn.execute(
        "SELECT scc_has_empty_member(%s::geometry) OR scc_has_empty_member(%s::geometry)",
        (a_hex, b_hex)).fetchone()[0]
    res["has_empty_member"] = has_empty
    if not has_empty:
        res.update(step="3d", reason="R3 disagrees but no EMPTY member")
        return res
    ca, cb = conn.execute(
        "SELECT encode(ST_AsEWKB(scc_remove_empty(%s::geometry)), 'hex'), "
        "encode(ST_AsEWKB(scc_remove_empty(%s::geometry)), 'hex')", (a_hex, b_hex)).fetchone()
    ca_wkt, how_ca = wkt_from_ewkb(conn, ca)
    cb_wkt, how_cb = wkt_from_ewkb(conn, cb)
    res.update(a_clean=ca_wkt, b_clean=cb_wkt)
    if ca_wkt is None or cb_wkt is None:
        res.update(step="3d", reason=f"no exact WKT after EMPTY removal ({how_ca}; {how_cb})")
        return res
    after = r3(ca_wkt, cb_wkt, pred)
    res["r3_after"] = after
    if after["disagree"]:
        res.update(step="3d", reason="R3 still disagrees after EMPTY removal")
    elif not after["complete"]:
        res.update(step="3d", reason="R3 after EMPTY removal incomplete (a route gave no value)")
    else:
        res.update(accepted=True, step="3d", reason="accepted")
    return res

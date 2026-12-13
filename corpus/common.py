"""Shared paths, geometry keys and per-geometry form features for the Q1 corpora.

No rule, database or oracle runs here: features describe the form of one parsed geometry only.

Key: sha256 of the geometry's WKB as parsed by shapely (little endian, extended flavour, up to
4 dimensions, no SRID). Normalised key: same over shapely.normalize(geometry).
"""
from __future__ import annotations

import os
import hashlib
import json
import math
from pathlib import Path

import numpy as np
import shapely

X = Path(os.environ.get("SCC_X_DIR", "experiment"))
D = Path(os.environ.get("SCC_DATA_DIR", "data"))
GEN_ROOT = D / "journal-2026-11-09" / "cell1" / "x"       # copy of the tavs package
if not GEN_ROOT.exists() and os.environ.get("SCC_X_DIR"):
    GEN_ROOT = X
OUT = D / "journal-2026-11-09" / "q1" / "corpus"
RUNS = {"run1": D / "comparison-2026-11-07", "run2": D / "comparison-arm2-2026-11-07"}
SWEEPS = {"run1": D / "pairs-run1-2026-11-07", "run2": D / "pairs-run2-2026-11-07"}

COLL_TYPES = {"MultiPoint", "MultiLineString", "MultiPolygon", "GeometryCollection"}
LINE_TYPES = {"LineString", "LinearRing"}
LEAF_DIM = {"Point": 0, "LineString": 1, "LinearRing": 1, "Polygon": 2}


def ro_uri(path: Path) -> str:
    from urllib.parse import quote
    return "file:" + quote(str(path).replace("\\", "/")) + "?mode=ro"


def to_wkb(g) -> bytes:
    return shapely.to_wkb(g, hex=False, output_dimension=4, byte_order=1, include_srid=False,
                          flavor="extended")


def key_of_wkb(wkb: bytes) -> str:
    return hashlib.sha256(wkb).hexdigest()


def keys_of(geoms) -> list:
    """Keys for an array of geometries (None stays None)."""
    wkbs = shapely.to_wkb(geoms, hex=False, output_dimension=4, byte_order=1,
                          include_srid=False, flavor="extended")
    return [None if w is None else hashlib.sha256(w).hexdigest() for w in wkbs], wkbs


def _members(g):
    return list(g.geoms) if g.geom_type in COLL_TYPES else []


def _nonempty_dim(g) -> int:
    """Highest dimension of the non-empty atomic parts of g (-1 if none)."""
    if g.is_empty:
        return -1
    if g.geom_type in COLL_TYPES:
        return max((_nonempty_dim(m) for m in g.geoms), default=-1)
    return LEAF_DIM.get(g.geom_type, -1)


def features(g) -> dict:
    """Form features of one parsed geometry. Walks the parsed structure; does not descend into
    an empty member (the member is what "remove empty members" would drop)."""
    f = {"gtype": g.geom_type, "is_empty": bool(g.is_empty), "srid": int(shapely.get_srid(g)),
         "has_z": bool(shapely.has_z(g)), "has_m": bool(shapely.has_m(g))}
    empties = []          # maximal empty members below the top level
    single_coll = []      # collections whose only member is a collection: "Outer>Inner" at path
    coll_member = []      # collections holding a collection member
    gc_member = False
    kinds = set()
    closed_nonsimple = []

    def walk(h, path):
        nonlocal gc_member
        t = h.geom_type
        if t in COLL_TYPES:
            ms = list(h.geoms)
            if len(ms) == 1 and ms[0].geom_type in COLL_TYPES:
                single_coll.append({"path": path, "outer": t, "inner": ms[0].geom_type})
            if any(m.geom_type in COLL_TYPES for m in ms):
                coll_member.append(path)
                if any(m.geom_type == "GeometryCollection" for m in ms):
                    gc_member = True
            ne_dim = max((_nonempty_dim(m) for m in ms if not m.is_empty), default=-1)
            for i, m in enumerate(ms):
                p = path + [i]
                if m.is_empty:
                    empties.append({"path": p, "type": m.geom_type,
                                    "dim": int(shapely.get_dimensions(m)),
                                    "parent": t, "parent_nonempty_dim": ne_dim})
                else:
                    walk(m, p)
            return
        if h.is_empty:
            return
        if t in LINE_TYPES:
            kinds.add("line")
            if h.is_closed and not h.is_simple:
                closed_nonsimple.append(path)
        elif t == "Point":
            kinds.add("point")
        elif t == "Polygon":
            kinds.add("polygon")

    walk(g, [])
    f["has_empty_member"] = bool(empties)
    f["empty_member_types"] = ";".join(sorted({e["type"] for e in empties})) or None
    f["empty_members"] = json.dumps(empties, separators=(",", ":")) if empties else None
    f["empty_dim_exceeds"] = any(e["dim"] > e["parent_nonempty_dim"] for e in empties)
    f["max_empty_member_dim"] = max((e["dim"] for e in empties), default=None)
    f["min_parent_nonempty_dim"] = min((e["parent_nonempty_dim"] for e in empties),
                                       default=None)
    f["single_coll_member_top"] = any(s["path"] == [] for s in single_coll)
    f["single_coll_member"] = bool(single_coll)
    f["single_coll_member_types"] = ";".join(sorted({f'{s["outer"]}>{s["inner"]}'
                                                     for s in single_coll})) or None
    f["has_coll_member"] = bool(coll_member)
    f["has_gc_member"] = gc_member
    f["has_point"] = "point" in kinds
    f["has_line"] = "line" in kinds
    f["has_polygon"] = "polygon" in kinds
    f["closed_nonsimple_line"] = bool(closed_nonsimple)
    f["closed_nonsimple_paths"] = json.dumps(closed_nonsimple) if closed_nonsimple else None
    xy = shapely.get_coordinates(g, include_z=True, include_m=True)
    vals = xy[~np.isnan(xy)] if xy.size else xy
    f["n_coords"] = int(len(xy))
    f["all_finite"] = bool(np.isfinite(vals).all()) if vals.size else True
    if vals.size and f["all_finite"]:
        f["all_int"] = bool((vals == np.round(vals)).all())
        f["max_abs_coord"] = float(np.abs(vals).max())
    elif vals.size:
        fin = vals[np.isfinite(vals)]
        f["all_int"] = False
        f["max_abs_coord"] = float(np.abs(fin).max()) if fin.size else None
    else:
        f["all_int"] = True
        f["max_abs_coord"] = None
    nk = shapely.normalize(g)
    f["norm_key"] = key_of_wkb(to_wkb(nk))
    return f


FEATURE_COLS = [
    ("gtype", "TEXT"), ("is_empty", "INTEGER"), ("srid", "INTEGER"), ("has_z", "INTEGER"),
    ("has_m", "INTEGER"), ("has_empty_member", "INTEGER"), ("empty_member_types", "TEXT"),
    ("empty_members", "TEXT"), ("empty_dim_exceeds", "INTEGER"),
    ("max_empty_member_dim", "INTEGER"), ("min_parent_nonempty_dim", "INTEGER"),
    ("single_coll_member_top", "INTEGER"), ("single_coll_member", "INTEGER"),
    ("single_coll_member_types", "TEXT"), ("has_coll_member", "INTEGER"),
    ("has_gc_member", "INTEGER"), ("has_point", "INTEGER"), ("has_line", "INTEGER"),
    ("has_polygon", "INTEGER"), ("closed_nonsimple_line", "INTEGER"),
    ("closed_nonsimple_paths", "TEXT"), ("n_coords", "INTEGER"), ("all_finite", "INTEGER"),
    ("all_int", "INTEGER"), ("max_abs_coord", "REAL"), ("norm_key", "TEXT"),
]


def sqlv(v):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, float) and math.isnan(v):
        return None
    return v

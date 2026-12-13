"""Structural form tests on one geometry or one pair, from the stored bytes or WKT (Shapely).

Used for two things only: (1) choosing same-form negatives for rule validation (the pool
filter, see FORM_DEFINITIONS), and (2) structural facts that SQL cannot see, because PostGIS
reports a collection whose members are all empty as memberless (ST_NumGeometries 0): the V1
dimension witness and the N2 nesting test. Every answer that decides a rule (matrices,
predicates, crashes, distances, simplicity in the rules themselves) comes from the servers.

Shapely keeps empty members of collections (GEOMETRYCOLLECTION (POINT EMPTY, ...),
MULTIPOINT (EMPTY, ...)), checked on shapely 2.2.0.
"""
from __future__ import annotations

import hashlib

import shapely

COLLECTION_TYPES = ("MultiPoint", "MultiLineString", "MultiPolygon", "GeometryCollection")
TYPE_DIM = {"Point": 0, "MultiPoint": 0, "LineString": 1, "LinearRing": 1,
            "MultiLineString": 1, "Polygon": 2, "MultiPolygon": 2}

# Written definitions of "same form" per rule; the pool filter implements them.
# A pair is unordered here: a form holds when it holds in either argument order.
FORM_DEFINITIONS = {
    "A": "either argument has an empty member at any nesting level (every one of the 254 A "
         "positives has one; the rule's own form is 'a RelateNG call on the pair', so the "
         "empty-member shape of its positives is used)",
    "Crash1594": "one argument is entirely empty and the other is a GeometryCollection that "
                 "holds an empty LineString or MultiLineString member (any level) and a "
                 "non-empty point part (the inventory's description of all 590 rows)",
    "B": "either argument has an empty member at any nesting level (the rule's repair is "
         "removing empty members, so the rule can only hold there)",
    "V1": "some collection in either argument has an empty member whose dimension is higher "
          "than every non-empty member of that collection (the rule's second condition)",
    "O1": "exactly one argument order passes the self-noding gate of rules.sql "
          "(req(first) OR mixed(second))",
    "O2": "in one order: the first argument has a non-empty LineString part and the second "
          "is a collection holding non-empty point and LineString parts",
    "N2": "either argument is a GeometryCollection whose only member is a collection",
    "N1": "either argument holds a closed LineString that is not simple (Shapely's is_simple "
          "for the filter; the rule itself asks PostGIS)",
}


def parse(text: str, fmt: str):
    if fmt == "hex":
        return shapely.from_wkb(bytes.fromhex(text))
    return shapely.from_wkt(text)


def gtype(g) -> str:
    return g.geom_type


def members(g) -> list:
    if gtype(g) in COLLECTION_TYPES:
        return list(shapely.get_parts(g))  # keeps empty members
    return []


def atoms(g):
    """Non-collection components at any level (empty ones included)."""
    if gtype(g) in COLLECTION_TYPES:
        for m in members(g):
            yield from atoms(m)
    else:
        yield g


def content_dim(g) -> int:
    """Dimension of the point set: highest type dimension over non-empty atoms; -1 if none."""
    ds = [TYPE_DIM[gtype(x)] for x in atoms(g) if not x.is_empty]
    return max(ds) if ds else -1


def empty_dim(g) -> int:
    """Dimension an empty member carries by its type: Point/MultiPoint 0, lines 1, polygons 2;
    an empty GeometryCollection the highest of its members' (-1 when it has none)."""
    if gtype(g) == "GeometryCollection":
        ds = [empty_dim(m) for m in members(g)]
        return max(ds) if ds else -1
    return TYPE_DIM[gtype(g)]


def has_empty_member(g) -> bool:
    for m in members(g):
        if m.is_empty or has_empty_member(m):
            return True
    return False


def v1_witnesses(g, path: str = "") -> list[dict]:
    """Empty members e of a collection C (any level) with empty_dim(e) > content_dim(n) for
    every non-empty member n of C. `vacuous` marks a C without non-empty members."""
    out = []
    ms = members(g)
    if not ms:
        return out
    nonempty = [content_dim(m) for m in ms if not m.is_empty]
    top = max(nonempty) if nonempty else -1
    for i, m in enumerate(ms, 1):
        if m.is_empty:
            d = empty_dim(m)
            if d > top:
                out.append({"path": f"{path}/{i}", "member": shapely.to_wkt(m), "dim": d,
                            "max_nonempty_dim": top, "vacuous": not nonempty,
                            "collection": gtype(g)})
        out += v1_witnesses(m, f"{path}/{i}")
    return out


def nested_one_member(g) -> bool:
    if gtype(g) != "GeometryCollection":
        return False
    ms = members(g)
    return len(ms) == 1 and gtype(ms[0]) in COLLECTION_TYPES


def line_parts(g) -> list:
    return [x for x in atoms(g) if gtype(x) in ("LineString", "LinearRing") and not x.is_empty]


def point_parts(g) -> list:
    return [x for x in atoms(g) if gtype(x) == "Point" and not x.is_empty]


def poly_parts(g) -> list:
    return [x for x in atoms(g) if gtype(x) == "Polygon" and not x.is_empty]


def closed_nonsimple_lines(g) -> int:
    n = 0
    for x in line_parts(g):
        c = shapely.get_coordinates(x)
        if len(c) >= 2 and (c[0] == c[-1]).all() and not shapely.is_simple(x):
            n += 1
    return n


def gate_req(g) -> bool:
    """Python mirror of scc_gate_req (rules.sql) for the pool filter."""
    if gtype(g) in ("Point", "MultiPoint", "Polygon", "MultiPolygon"):
        return False
    nmembers = len(members(g)) if gtype(g) in COLLECTION_TYPES else 1
    if poly_parts(g) and nmembers == 1:
        return False
    return True


def gate_mixed(g) -> bool:
    return bool(poly_parts(g)) and bool(line_parts(g))


def empty_line_member(g) -> bool:
    for m in members(g):
        if gtype(m) in ("LineString", "MultiLineString") and m.is_empty:
            return True
        if empty_line_member(m):
            return True
    return False


def forms(a, b) -> dict[str, bool]:
    """Same-form flags of the unordered pair {a, b} (FORM_DEFINITIONS)."""
    e = has_empty_member(a) or has_empty_member(b)

    def c1594(x, y):
        return (x.is_empty and gtype(y) == "GeometryCollection" and empty_line_member(y)
                and bool(point_parts(y)))

    def o2(x, y):
        return bool(line_parts(x)) and gtype(y) in COLLECTION_TYPES and bool(point_parts(y)) \
            and bool(line_parts(y))

    gab = gate_req(a) or gate_mixed(b)
    gba = gate_req(b) or gate_mixed(a)
    return {
        "A": e,
        "Crash1594": c1594(a, b) or c1594(b, a),
        "B": e,
        "V1": bool(v1_witnesses(a) or v1_witnesses(b)),
        "O1": gab != gba,
        "O2": o2(a, b) or o2(b, a),
        "N2": nested_one_member(a) or nested_one_member(b),
        "N1": closed_nonsimple_lines(a) > 0 or closed_nonsimple_lines(b) > 0,
    }


def norm_key(a, b) -> str:
    """Normalised unordered input: Shapely's re-encoded WKB of each geometry (same doubles,
    SRID dropped), sorted, hashed."""
    ha = shapely.to_wkb(a, hex=True, include_srid=False)
    hb = shapely.to_wkb(b, hex=True, include_srid=False)
    lo, hi = sorted((ha, hb))
    return hashlib.sha256(f"{lo}:{hi}".encode()).hexdigest()[:24]

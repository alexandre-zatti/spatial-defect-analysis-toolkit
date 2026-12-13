"""Unit check of scc_remove_empty / scc_has_empty_member on hand-made geometries (pinned image).

Each case: input WKT, expected output WKT (ST_AsText), expected has-empty-member flag. Also
checks that every kept member is byte-identical (EWKB) to the corresponding input member, and
that inputs without empty members come back byte-identical.
"""
from __future__ import annotations

import json
import sys

from . import pg

CASES = [
    # (input, expected ST_AsText of output, expected has_empty_member)
    ("GEOMETRYCOLLECTION(POLYGON EMPTY,POINT(427915 711408))",
     "GEOMETRYCOLLECTION(POINT(427915 711408))", True),
    ("MULTIPOLYGON(EMPTY,((0 0,1 0,0 1,0 0)),((0 0,-1 0,0 -1,0 0)))",
     "MULTIPOLYGON(((0 0,1 0,0 1,0 0)),((0 0,-1 0,0 -1,0 0)))", True),
    ("MULTIPOINT(EMPTY,(2 2))", "MULTIPOINT((2 2))", True),
    ("MULTILINESTRING(EMPTY,(0 0,1 1))", "MULTILINESTRING((0 0,1 1))", True),
    # nested, mixed
    ("GEOMETRYCOLLECTION(GEOMETRYCOLLECTION(LINESTRING EMPTY,POINT(1 1)),MULTIPOINT(EMPTY,(2 2)),"
     "POLYGON EMPTY,GEOMETRYCOLLECTION(POINT EMPTY),POLYGON((0 0,4 0,0 4,0 0)))",
     "GEOMETRYCOLLECTION(GEOMETRYCOLLECTION(POINT(1 1)),MULTIPOINT((2 2)),"
     "POLYGON((0 0,4 0,0 4,0 0)))", True),
    ("GEOMETRYCOLLECTION(GEOMETRYCOLLECTION(GEOMETRYCOLLECTION(POLYGON EMPTY)),POINT(5 5))",
     "GEOMETRYCOLLECTION(POINT(5 5))", True),
    # homogeneous members must stay a GEOMETRYCOLLECTION, not become MULTI*
    ("GEOMETRYCOLLECTION(POINT EMPTY,POINT(1 2),POINT(3 4))",
     "GEOMETRYCOLLECTION(POINT(1 2),POINT(3 4))", True),
    # a single kept member must stay MULTI*
    ("MULTIPOLYGON(EMPTY,((0 0,1 0,0 1,0 0)))", "MULTIPOLYGON(((0 0,1 0,0 1,0 0)))", True),
    # all members empty: empty collection of the same type
    ("GEOMETRYCOLLECTION(POINT EMPTY,LINESTRING EMPTY)", "GEOMETRYCOLLECTION EMPTY", True),
    ("MULTIPOINT(EMPTY)", "MULTIPOINT EMPTY", True),
    # nothing to remove: unchanged
    ("GEOMETRYCOLLECTION(POINT(1 2),LINESTRING(0 0,1 1))",
     "GEOMETRYCOLLECTION(POINT(1 2),LINESTRING(0 0,1 1))", False),
    ("GEOMETRYCOLLECTION EMPTY", "GEOMETRYCOLLECTION EMPTY", False),
    ("POLYGON EMPTY", "POLYGON EMPTY", False),
    ("POINT(1 2)", "POINT(1 2)", False),
    # Z kept
    ("GEOMETRYCOLLECTION Z (POINT Z EMPTY,POINT Z (1 2 3))",
     "GEOMETRYCOLLECTION Z (POINT Z (1 2 3))", True),
]
# doubles that do not survive a short decimal print: kept members must be byte-identical
DOUBLES = ("SELECT ST_Collect(ARRAY[ST_GeomFromText('POLYGON EMPTY'), "
           "ST_Translate(ST_GeomFromText('POLYGON((0 0,1 0,0 1,0 0))'), 0.1 + 0.2, 1e15 / 3), "
           "ST_Rotate(ST_GeomFromText('POINT(1692651095823230 3040106762866830)'), 0.3)])")


def main() -> int:
    pg.ensure_work_db("pinned")
    fails = []
    with pg.connect("pinned") as c:
        for wkt, want, want_flag in CASES:
            got, flag, same_if_clean, leaves_in, leaves_out = c.execute(
                """WITH g AS (SELECT ST_GeomFromText(%s) g),
                        r AS (SELECT g, scc_remove_empty(g) r FROM g)
                   SELECT ST_AsText(r), scc_has_empty_member(g),
                          scc_has_empty_member(g) OR ST_AsEWKB(r) = ST_AsEWKB(g),
                          (SELECT array_agg(ST_AsEWKB(d.geom) ORDER BY d.path)
                             FROM ST_Dump(g) d WHERE NOT ST_IsEmpty(d.geom)),
                          (SELECT array_agg(ST_AsEWKB(d.geom) ORDER BY d.path)
                             FROM ST_Dump(r) d WHERE NOT ST_IsEmpty(d.geom))
                   FROM r""", (wkt,)).fetchone()
            ok = (got == want and flag == want_flag and same_if_clean
                  and leaves_in == leaves_out)
            print(f"{'ok  ' if ok else 'FAIL'} {wkt}\n     -> {got} (has_empty={flag})")
            if not ok:
                fails.append(wkt)
        # byte identity of kept leaves, in order, on awkward doubles
        g_hex = c.execute(f"SELECT encode(ST_AsEWKB(({DOUBLES})), 'hex')").fetchone()[0]
        leaves_in = [r[0] for r in c.execute(
            "SELECT ST_AsEWKB(geom) FROM ST_Dump(%s::geometry) WHERE NOT ST_IsEmpty(geom) "
            "ORDER BY path", (g_hex,))]
        leaves_out = [r[0] for r in c.execute(
            "SELECT ST_AsEWKB(geom) FROM ST_Dump(scc_remove_empty(%s::geometry)) ORDER BY path",
            (g_hex,))]
        t_in, t_out = c.execute("SELECT ST_GeometryType(%s::geometry), "
                                "ST_GeometryType(scc_remove_empty(%s::geometry))",
                                (g_hex, g_hex)).fetchone()
        ok = leaves_in == leaves_out and len(leaves_out) == 2 and t_in == t_out
        print(f"{'ok  ' if ok else 'FAIL'} awkward doubles: {len(leaves_out)} kept leaves "
              f"byte-identical={leaves_in == leaves_out}, type {t_in} -> {t_out}")
        if not ok:
            fails.append("awkward doubles")
    print(json.dumps({"cases": len(CASES) + 1, "failed": fails}))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())

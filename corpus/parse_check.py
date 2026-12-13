"""Check that empty members and nested collections survive parsing (WKT and WKB round trip) and
that the feature walk sees them. Writes OUT/parse_check.json; exit code 1 if any check fails."""
import json
import os
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import shapely  # noqa: E402

from common import OUT, features, to_wkb  # noqa: E402

CASES = [
    # (wkt, expected feature subset)
    ("GEOMETRYCOLLECTION (POINT (1 1), LINESTRING EMPTY)",
     {"has_empty_member": True, "empty_member_types": "LineString", "empty_dim_exceeds": True,
      "max_empty_member_dim": 1, "min_parent_nonempty_dim": 0, "has_point": True,
      "has_line": False}),
    ("GEOMETRYCOLLECTION (GEOMETRYCOLLECTION (POINT (1 1)))",
     {"single_coll_member_top": True, "single_coll_member": True, "has_coll_member": True,
      "has_gc_member": True, "single_coll_member_types": "GeometryCollection>GeometryCollection"}),
    ("GEOMETRYCOLLECTION (GEOMETRYCOLLECTION (LINESTRING (0 0, 10 10), "
     "POLYGON ((-2 -1, 4 -1, 4 6, -2 6, -2 -1))))",
     {"single_coll_member_top": True, "has_line": True, "has_polygon": True}),
    ("GEOMETRYCOLLECTION (MULTIPOLYGON (((0 0, 1 0, 1 1, 0 0))))",
     {"single_coll_member_top": True, "has_gc_member": False,
      "single_coll_member_types": "GeometryCollection>MultiPolygon"}),
    ("GEOMETRYCOLLECTION (POINT (1 1), GEOMETRYCOLLECTION (POLYGON EMPTY, POINT (2 2)))",
     {"has_empty_member": True, "empty_member_types": "Polygon", "empty_dim_exceeds": True,
      "single_coll_member": False, "has_coll_member": True}),
    ("GEOMETRYCOLLECTION (POLYGON ((0 0, 4 0, 4 4, 0 0)), MULTILINESTRING EMPTY)",
     {"has_empty_member": True, "empty_dim_exceeds": False, "max_empty_member_dim": 1,
      "min_parent_nonempty_dim": 2}),
    ("MULTIPOINT ((1 1), EMPTY)",
     {"has_empty_member": True, "empty_member_types": "Point", "empty_dim_exceeds": False}),
    ("MULTILINESTRING ((0 0, 1 1), EMPTY)",
     {"has_empty_member": True, "empty_member_types": "LineString"}),
    ("GEOMETRYCOLLECTION (GEOMETRYCOLLECTION EMPTY, POINT (0 0))",
     {"has_empty_member": True, "empty_member_types": "GeometryCollection",
      "max_empty_member_dim": -1, "empty_dim_exceeds": False}),
    ("GEOMETRYCOLLECTION EMPTY", {"is_empty": True, "has_empty_member": False,
                                  "all_int": True}),
    ("POINT EMPTY", {"is_empty": True, "has_empty_member": False}),
    ("LINESTRING (0 0, 2 2, 2 0, 0 2, 0 0)", {"closed_nonsimple_line": True, "has_line": True}),
    ("LINESTRING (0 0, 2 0, 2 2, 0 0)", {"closed_nonsimple_line": False}),
    ("GEOMETRYCOLLECTION (POINT (5 5), LINESTRING (0 0, 2 2, 2 0, 0 2, 0 0))",
     {"closed_nonsimple_line": True, "has_point": True}),
    ("POLYGON ((0 0, 2 2, 2 0, 0 2, 0 0))", {"closed_nonsimple_line": False,
                                            "has_polygon": True}),
    ("POINT (1.5 -3)", {"all_int": False, "max_abs_coord": 3.0}),
    ("POINT (1048576 -3)", {"all_int": True, "max_abs_coord": 1048576.0}),
    ("POINT Z (1 2 3.5)", {"all_int": False, "has_z": True}),
]


def main() -> int:
    out, ok_all = [], True
    for wkt, exp in CASES:
        g = shapely.from_wkt(wkt)
        w = to_wkb(g)
        g2 = shapely.from_wkb(w)
        rt_wkb = to_wkb(g2) == w
        rt_wkt = shapely.to_wkt(g2, rounding_precision=-1) == shapely.to_wkt(
            g, rounding_precision=-1)
        f = features(g)
        bad = {k: (f.get(k), v) for k, v in exp.items() if f.get(k) != v}
        ok = rt_wkb and rt_wkt and not bad
        ok_all &= ok
        out.append({"wkt": wkt, "parsed_wkt": shapely.to_wkt(g, rounding_precision=-1),
                    "wkb_roundtrip_equal": rt_wkb, "wkt_after_wkb_equal": rt_wkt,
                    "expected": exp, "mismatched": {k: list(v) for k, v in bad.items()},
                    "ok": ok, "features": f})
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "parse_check.json").write_text(json.dumps(
        {"shapely": shapely.__version__, "geos": shapely.geos_version_string,
         "all_ok": ok_all, "cases": out}, indent=1), encoding="utf-8")
    for c in out:
        print("OK " if c["ok"] else "BAD", c["wkt"], "->", c["parsed_wkt"],
              c["mismatched"] or "")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())

-- Ledger rule helpers. Loaded after
-- remove_empty.sql (scc_remove_empty, scc_is_plain_collection, scc_empty_like), byte-identical
-- to match/scc_match/remove_empty.sql.

-- O1: copy of RelateNG's self-noding gate. Order (a, b) is noded when scc_gate_req(a) OR scc_gate_mixed(b).
CREATE OR REPLACE FUNCTION scc_gate_req(g geometry) RETURNS boolean LANGUAGE sql AS $$
 SELECT CASE WHEN GeometryType(g) IN ('POINT','MULTIPOINT','POLYGON','MULTIPOLYGON') THEN false
   WHEN NOT ST_IsEmpty(ST_CollectionExtract(g,3)) AND ST_NumGeometries(g)=1 THEN false ELSE true END $$;
CREATE OR REPLACE FUNCTION scc_gate_mixed(g geometry) RETURNS boolean LANGUAGE sql AS $$
 SELECT NOT ST_IsEmpty(ST_CollectionExtract(g,3)) AND NOT ST_IsEmpty(ST_CollectionExtract(g,2)) $$;

-- Transpose of a DE-9IM matrix.
CREATE OR REPLACE FUNCTION scc_tr(m text) RETURNS text LANGUAGE sql IMMUTABLE AS $$
 SELECT substr(m,1,1)||substr(m,4,1)||substr(m,7,1)||substr(m,2,1)||substr(m,5,1)||substr(m,8,1)||substr(m,3,1)||substr(m,6,1)||substr(m,9,1) $$;

-- N2 repair: a GeometryCollection whose only member is a collection is replaced by a
-- GeometryCollection of that member's members (same point set, same member bytes);
-- anything else is returned unchanged. ST_ForceCollection turns a Multi* member into the
-- GeometryCollection of its members and leaves a GeometryCollection member as it is.
-- (A collection whose members are all empty is memberless to PostGIS and is returned
-- unchanged; the rule reports that case as a rule error.)
CREATE OR REPLACE FUNCTION scc_flatten_nested(g geometry) RETURNS geometry
LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE m geometry;
BEGIN
  IF ST_GeometryType(g) <> 'ST_GeometryCollection' OR COALESCE(ST_NumGeometries(g), 0) <> 1 THEN
    RETURN g;
  END IF;
  m := ST_GeometryN(g, 1);
  IF NOT scc_is_plain_collection(m) THEN
    RETURN g;
  END IF;
  RETURN ST_SetSRID(ST_ForceCollection(m), ST_SRID(g));
END $$;

-- N1 repair: every closed LineString that is not simple, at any level, is replaced by the
-- MultiLineString of its segments (ST_DumpSegments, same doubles). Inside a
-- MultiLineString the segments become members of that MultiLineString (a MultiLineString
-- cannot hold one); inside a GeometryCollection the line becomes a MultiLineString member;
-- a bare such LineString becomes the MultiLineString. Nothing to replace: g unchanged.
CREATE OR REPLACE FUNCTION scc_line_segments(l geometry) RETURNS geometry[]
LANGUAGE sql IMMUTABLE STRICT AS $$
  SELECT array_agg(s.geom ORDER BY s.path) FROM ST_DumpSegments(l) s
$$;

CREATE OR REPLACE FUNCTION scc_is_closed_nonsimple(l geometry) RETURNS boolean
LANGUAGE sql IMMUTABLE STRICT AS $$
  SELECT ST_GeometryType(l) = 'ST_LineString' AND NOT ST_IsEmpty(l) AND ST_IsClosed(l)
         AND NOT ST_IsSimple(l)
$$;

CREATE OR REPLACE FUNCTION scc_split_closed_nonsimple(g geometry) RETURNS geometry
LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
  t text := ST_GeometryType(g);
  parts geometry[] := '{}';
  m geometry; r geometry;
  changed boolean := false;
BEGIN
  IF t = 'ST_LineString' THEN
    IF scc_is_closed_nonsimple(g) THEN
      RETURN ST_SetSRID(ST_Multi(ST_Collect(scc_line_segments(g))), ST_SRID(g));
    END IF;
    RETURN g;
  END IF;
  IF t NOT IN ('ST_MultiLineString', 'ST_GeometryCollection') OR ST_IsEmpty(g) THEN
    RETURN g;
  END IF;
  FOR i IN 1 .. COALESCE(ST_NumGeometries(g), 0) LOOP
    m := ST_GeometryN(g, i);
    IF t = 'ST_MultiLineString' THEN
      IF scc_is_closed_nonsimple(m) THEN
        parts := parts || scc_line_segments(m); changed := true;
      ELSE
        parts := parts || m;
      END IF;
    ELSE
      r := scc_split_closed_nonsimple(m);
      IF ST_AsEWKB(r) <> ST_AsEWKB(m) THEN changed := true; END IF;
      parts := parts || r;
    END IF;
  END LOOP;
  IF NOT changed THEN
    RETURN g;
  END IF;
  r := ST_Collect(parts);
  IF t = 'ST_GeometryCollection' AND ST_GeometryType(r) <> 'ST_GeometryCollection' THEN
    r := ST_ForceCollection(r);
  ELSIF t = 'ST_MultiLineString' THEN
    r := ST_Multi(r);
  END IF;
  RETURN ST_SetSRID(r, ST_SRID(g));
END $$;

-- N1 form: number of closed non-simple LineStrings at any level.
CREATE OR REPLACE FUNCTION scc_n_closed_nonsimple(g geometry) RETURNS int
LANGUAGE sql IMMUTABLE STRICT AS $$
  SELECT count(*)::int FROM ST_Dump(g) d WHERE scc_is_closed_nonsimple(d.geom)
$$;

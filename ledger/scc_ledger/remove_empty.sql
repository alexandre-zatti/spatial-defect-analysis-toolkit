-- EMPTY removal for the B rule (matching rules and the conditional second run): every MULTI or mixed collection is rebuilt from its non-empty
-- members, recursively, keeping its collection type. Done in SQL so the stored doubles of the
-- kept members are never re-parsed or re-printed.
--
-- Collections handled: MultiPoint, MultiLineString, MultiPolygon, GeometryCollection. Any other
-- geometry (including a whole-empty single geometry such as POLYGON EMPTY, which is not a
-- member of anything) is returned unchanged. A collection with nothing to remove is returned
-- as the same value, byte for byte.

CREATE OR REPLACE FUNCTION scc_is_plain_collection(g geometry) RETURNS boolean
LANGUAGE sql IMMUTABLE STRICT AS $$
  SELECT ST_GeometryType(g) IN ('ST_MultiPoint', 'ST_MultiLineString', 'ST_MultiPolygon',
                                'ST_GeometryCollection')
$$;

-- Empty collection of g's type, SRID and dimensions.
CREATE OR REPLACE FUNCTION scc_empty_like(g geometry) RETURNS geometry
LANGUAGE sql IMMUTABLE STRICT AS $$
  SELECT CASE ST_Zmflag(g) WHEN 1 THEN ST_Force3DM(e) WHEN 2 THEN ST_Force3DZ(e)
                           WHEN 3 THEN ST_Force4D(e) ELSE e END
  FROM (SELECT ST_GeomFromText(upper(substr(ST_GeometryType(g), 4)) || ' EMPTY', ST_SRID(g)) e) x
$$;

-- PostGIS treats a collection whose members are all empty as empty: ST_NumGeometries gives 0
-- and ST_GeometryN gives NULL, so its members cannot be listed. Such a collection has empty
-- members exactly when its bytes differ from the memberless empty collection of its type.
CREATE OR REPLACE FUNCTION scc_has_empty_member(g geometry) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
  m geometry;
BEGIN
  IF NOT scc_is_plain_collection(g) THEN
    RETURN false;
  END IF;
  IF ST_IsEmpty(g) THEN
    RETURN ST_AsEWKB(g) <> ST_AsEWKB(scc_empty_like(g));
  END IF;
  FOR i IN 1 .. COALESCE(ST_NumGeometries(g), 0) LOOP
    m := ST_GeometryN(g, i);
    IF ST_IsEmpty(m) OR scc_has_empty_member(m) THEN
      RETURN true;
    END IF;
  END LOOP;
  RETURN false;
END
$$;

CREATE OR REPLACE FUNCTION scc_remove_empty(g geometry) RETURNS geometry
LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
  t text := ST_GeometryType(g);
  parts geometry[] := '{}';
  m geometry;
  orig geometry;
  changed boolean := false;
  r geometry;
BEGIN
  IF NOT scc_is_plain_collection(g) THEN
    RETURN g;
  END IF;
  IF ST_IsEmpty(g) THEN                      -- only empty members, or none
    r := scc_empty_like(g);
    RETURN CASE WHEN ST_AsEWKB(r) = ST_AsEWKB(g) THEN g ELSE r END;
  END IF;
  FOR i IN 1 .. COALESCE(ST_NumGeometries(g), 0) LOOP
    orig := ST_GeometryN(g, i);
    m := scc_remove_empty(orig);
    IF ST_IsEmpty(m) THEN
      changed := true;                       -- an empty member (or one emptied by recursion)
    ELSE
      IF ST_AsEWKB(m) <> ST_AsEWKB(orig) THEN
        changed := true;                     -- a nested collection lost members
      END IF;
      parts := parts || m;
    END IF;
  END LOOP;
  IF NOT changed THEN
    RETURN g;
  END IF;
  IF cardinality(parts) = 0 THEN
    r := scc_empty_like(g);
  ELSE
    r := ST_Collect(parts);
    IF t = 'ST_GeometryCollection' AND ST_GeometryType(r) <> 'ST_GeometryCollection' THEN
      r := ST_ForceCollection(r);
    ELSIF t <> 'ST_GeometryCollection' AND ST_GeometryType(r) <> t THEN
      r := ST_Multi(r);
    END IF;
  END IF;
  IF ST_GeometryType(r) <> t OR ST_SRID(r) <> ST_SRID(g) OR ST_Zmflag(r) <> ST_Zmflag(g) THEN
    RAISE EXCEPTION 'scc_remove_empty: type/SRID/dimension not kept: % -> %',
      ST_AsText(g), ST_AsText(r);
  END IF;
  RETURN r;
END
$$;

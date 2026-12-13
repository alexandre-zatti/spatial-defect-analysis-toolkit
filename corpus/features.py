"""Per-geometry features, once per distinct geometry key over both corpora (geom tables of
OUT/e3.sqlite and OUT/spatter.sqlite). Writes OUT/features.sqlite, table features(key, ...).
Also checks that each stored WKB parses back to the same WKB (wkb_roundtrip)."""
import sqlite3
import os
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import FEATURE_COLS, OUT, features, ro_uri, sqlv, to_wkb  # noqa: E402

import shapely  # noqa: E402


def main() -> int:
    t0 = time.time()
    dst_path = OUT / "features.sqlite"
    if dst_path.exists():
        dst_path.unlink()
    dst = sqlite3.connect(dst_path)
    cols = ["key"] + [c for c, _ in FEATURE_COLS] + ["wkb_roundtrip", "parse_error", "error"]
    dst.execute("CREATE TABLE features (key TEXT PRIMARY KEY, "
                + ", ".join(f"{c} {t}" for c, t in FEATURE_COLS)
                + ", wkb_roundtrip INTEGER, parse_error TEXT, error TEXT, in_e3 INTEGER, "
                "in_spatter INTEGER)")
    done = {}
    n = 0
    for corpus in ("e3", "spatter"):
        src = sqlite3.connect(ro_uri(OUT / f"{corpus}.sqlite"), uri=True)
        batch = []
        for key, wkb, perr in src.execute("SELECT key, wkb, parse_error FROM geom"):
            if key in done:
                done[key].add(corpus)
                continue
            done[key] = {corpus}
            row = {c: None for c in cols}
            row["key"] = key
            row["parse_error"] = perr
            if wkb is not None:
                try:
                    g = shapely.from_wkb(wkb)
                    row["wkb_roundtrip"] = int(to_wkb(g) == wkb)
                    row.update(features(g))
                except Exception as exc:  # noqa: BLE001
                    row["error"] = f"{type(exc).__name__}: {exc}"[:300]
            batch.append([sqlv(row[c]) for c in cols])
            n += 1
            if len(batch) >= 20000:
                dst.executemany(f"INSERT INTO features ({','.join(cols)}) VALUES "
                                f"({','.join('?' * len(cols))})", batch)
                dst.commit()
                batch = []
                print(f"{corpus}: {n} geometries, {time.time() - t0:.0f} s", flush=True)
        if batch:
            dst.executemany(f"INSERT INTO features ({','.join(cols)}) VALUES "
                            f"({','.join('?' * len(cols))})", batch)
        src.close()
        dst.commit()
    dst.executemany("UPDATE features SET in_e3=?, in_spatter=? WHERE key=?",
                    [(int("e3" in v), int("spatter" in v), k) for k, v in done.items()])
    dst.commit()
    dst.close()
    print(f"done: {n} distinct geometries, {time.time() - t0:.0f} s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

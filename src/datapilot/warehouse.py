"""Build the TPC-DS warehouse in DuckDB.

TPC-DS is the industry-standard decision-support schema: a retail company with
store, catalog and web channels, 24 tables, and fact tables in the millions of
rows at scale factor 1. It is used here as a stand-in for a real enterprise
warehouse precisely because nobody tuned it for this project.
"""

from __future__ import annotations

from pathlib import Path

import duckdb

from datapilot.semantic import REGIONS


def build(path: str | Path, scale: float = 1.0) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    conn = duckdb.connect(str(path))
    conn.execute("INSTALL tpcds; LOAD tpcds;")
    conn.execute(f"CALL dsdgen(sf={scale})")
    conn.execute("CREATE TABLE region_map (state VARCHAR, region VARCHAR)")
    conn.executemany("INSERT INTO region_map VALUES (?, ?)",
                     [(s, r) for r, states in REGIONS.items() for s in states])
    conn.close()
    return path


def schema(conn: duckdb.DuckDBPyConnection) -> dict[str, dict[str, str]]:
    """{table: {column: type}} - input for column resolution in governance."""
    out: dict[str, dict[str, str]] = {}
    for t, c, ty in conn.execute(
        "SELECT table_name, column_name, data_type FROM information_schema.columns "
        "WHERE table_schema='main' ORDER BY table_name, ordinal_position"
    ).fetchall():
        out.setdefault(t, {})[c] = ty
    return out

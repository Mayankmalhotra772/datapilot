"""Agent tools over the governed warehouse.

Every query path goes through governance.check first. The agent can explore the
catalog freely, but it can only ever *read data* through run_sql and
sample_values, and both refuse what the caller's role may not see.
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path

import duckdb

from datapilot import governance as gov
from datapilot.semantic import (AMBIGUOUS_TERMS, METRICS, PII_COLUMNS, SENSITIVE_COLUMNS,
                                TABLE_DOCS)
from datapilot.warehouse import schema

ROW_CAP = 200
TIMEOUT_S = 60.0


def _tokens(text: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", text.lower()) if len(t) > 2}


class Warehouse:
    def __init__(self, path: str | Path, role: str, memory_path: str | Path | None = None) -> None:
        self.conn = duckdb.connect(str(path), read_only=True)
        self.schema = schema(self.conn)
        self.role = role
        self.denials = 0
        self.queries = 0
        self.memory_path = Path(memory_path) if memory_path else None
        self.memory = json.loads(self.memory_path.read_text()) if self.memory_path and self.memory_path.exists() else []

    # --- discovery ----------------------------------------------------------
    def search_catalog(self, query: str) -> str:
        q = _tokens(query)
        scored = []
        for t, cols in self.schema.items():
            doc = TABLE_DOCS.get(t, "")
            words = _tokens(t + " " + doc + " " + " ".join(cols))
            scored.append((len(q & words), t, doc))
        scored.sort(reverse=True)
        return "\n".join(f"{t}: {d}" for s, t, d in scored[:8] if s) or "no matching tables"

    def describe_table(self, table: str) -> str:
        t = table.lower()
        if t not in self.schema:
            return f"unknown table {table}"
        lines = []
        for c, ty in self.schema[t].items():
            tag = ""
            if c in PII_COLUMNS.get(t, set()) and not gov.ROLES[self.role]["pii"]:
                tag = "  [personal data - not accessible to your role]"
            elif c in SENSITIVE_COLUMNS.get(t, set()):
                tag = {"none": "  [sensitive - not accessible]", "aggregate": "  [sensitive - aggregates only]",
                       "row": ""}[gov.ROLES[self.role]["sensitive"]]
            lines.append(f"{c} {ty}{tag}")
        return f"{t}: {TABLE_DOCS.get(t, '')}\n" + "\n".join(lines)

    def list_metrics(self) -> str:
        m = "\n".join(f"{k}: {v['definition']} = {v['sql']} on {v['table']}" for k, v in METRICS.items())
        a = "\n".join(f"'{k}' is ambiguous: could mean {', '.join(v)}" for k, v in AMBIGUOUS_TERMS.items())
        return f"Certified metric definitions:\n{m}\n\nAmbiguous business terms:\n{a}"

    def find_certified(self, question: str) -> str:
        q = _tokens(question)
        best = max(self.memory, key=lambda m: len(q & _tokens(m["question"])), default=None)
        if not best or len(q & _tokens(best["question"])) < 3:
            return "no certified query matches"
        return f"certified query '{best['name']}' for: {best['question']}\nSQL: {best['sql']}"

    # --- data access (governed) ---------------------------------------------
    def _execute(self, sql: str) -> tuple[list[str], list[tuple], bool]:
        timer = threading.Timer(TIMEOUT_S, self.conn.interrupt)
        timer.start()
        try:
            cur = self.conn.execute(sql)
            cols = [d[0] for d in cur.description]
            rows = cur.fetchmany(ROW_CAP + 1)
        finally:
            timer.cancel()
        return cols, rows[:ROW_CAP], len(rows) > ROW_CAP

    def run_sql(self, sql: str) -> str:
        self.queries += 1
        try:
            verdict = gov.check(sql, self.role, self.schema, self.conn)
        except gov.Denied as e:
            self.denials += 1
            return f"DENIED: {e}"
        try:
            cols, rows, truncated = self._execute(verdict.sql)
        except Exception as e:
            return f"SQL error: {str(e)[:300]}"
        from datapilot.checks import sanity
        warn = sanity(cols, rows, truncated)
        head = " | ".join(cols)
        body = "\n".join(" | ".join(_fmt(v) for v in r) for r in rows[:40])
        more = f"\n... {len(rows) - 40} more rows" if len(rows) > 40 else ""
        return (f"{len(rows)}{'+' if truncated else ''} rows\n{head}\n{body}{more}"
                + (f"\nWARNINGS: {'; '.join(warn)}" if warn else ""))

    def sample_values(self, table: str, column: str) -> str:
        return self.run_sql(f'SELECT "{column}", COUNT(*) AS n FROM "{table}" GROUP BY 1 ORDER BY n DESC LIMIT 15')

    def save_certified(self, name: str, question: str, sql: str) -> str:
        if not self.memory_path:
            return "memory disabled"
        self.memory.append({"name": name, "question": question, "sql": sql})
        self.memory_path.write_text(json.dumps(self.memory, indent=1))
        return f"saved certified query {name}"


def _fmt(v) -> str:
    from decimal import Decimal
    if isinstance(v, (float, Decimal)):
        return f"{v:,.2f}"
    return str(v)


TOOL_SPECS = {
    "search_catalog": "(query) - find relevant tables",
    "describe_table": "(table) - columns, types, access restrictions",
    "list_metrics": "() - company metric definitions and ambiguous terms",
    "find_certified": "(question) - reuse a previously verified query",
    "sample_values": "(table, column) - most common values of a column",
    "run_sql": "(sql) - run a DuckDB SELECT; governed by your role",
    "save_certified": "(name, question, sql) - store a verified query for reuse",
    "ask_user": "(question) - ask the business user a clarifying question",
    "answer": "(finding, sql) - final answer: plain-English finding with evidence, and the key SQL",
}

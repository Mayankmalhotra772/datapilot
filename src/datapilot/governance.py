"""Query governance, enforced before a query touches the warehouse.

Checks, in order, all on the parsed query rather than its text:

    1. single read-only SELECT (same allowlist approach as the text-to-SQL guard)
    2. column-level access: every column the query references - in SELECT, WHERE,
       JOIN, GROUP BY, ORDER BY, inside CTEs and subqueries, and behind aliases or
       `SELECT *` - is resolved to its real table and checked against the role
    3. sensitive attributes may appear only inside aggregates or GROUP BY
    4. estimated cost from the planner, refused above a budget

Why every clause and not just SELECT: `WHERE c_email_address = 'x@y.com'` returns
no email, but a count of 1 versus 0 confirms that person is a customer. Filtering
on personal data leaks it as surely as selecting it.

Why parse and not keyword-match: `SELECT x.c_email_address AS e FROM customer x`
contains no table name next to the column, and `SELECT *` contains no column
names at all. Only a scope-aware resolution sees both.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

from datapilot.semantic import PII_COLUMNS, SENSITIVE_COLUMNS

ROLES = {
    # can see PII: nobody below admin
    "admin": {"pii": True, "sensitive": "row"},
    "marketing": {"pii": False, "sensitive": "aggregate"},
    "analyst": {"pii": False, "sensitive": "none"},
}

MAX_ESTIMATED_ROWS = 50_000_000
_FORBIDDEN = (exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Create, exp.Alter,
              exp.Attach, exp.Detach, exp.Pragma, exp.Command, exp.Copy)
_FILE_FUNCS = re.compile(r"\b(read_csv|read_parquet|read_json|read_text|read_blob|glob|"
                         r"httpfs|install|load)\b", re.I)


class Denied(Exception):
    """Query refused by governance. Message is safe to show the agent."""


@dataclass
class Verdict:
    sql: str
    tables: set[str] = field(default_factory=set)
    columns: set[tuple[str, str]] = field(default_factory=set)
    estimated_rows: int | None = None


def _referenced_columns(tree: exp.Expression) -> set[tuple[str, str, exp.Column]]:
    """(real_table, column, node) for every column reference, through aliases and CTEs."""
    found = set()
    for scope in traverse_scope(tree):
        for col in scope.columns:
            source = scope.sources.get(col.table)
            if isinstance(source, exp.Table):
                found.add((source.name.lower(), col.name.lower(), col))
            # Columns of a CTE/subquery are checked inside that inner scope, where
            # they resolve to real tables - so an alias can't launder a PII column.
    return found


def _inside_aggregate_or_group(node: exp.Column) -> bool:
    """True if the column is aggregated, or is itself a grouping key of its SELECT."""
    p = node.parent
    while p is not None:
        if isinstance(p, (exp.AggFunc, exp.Group)):
            return True
        if isinstance(p, exp.Select):
            group = p.args.get("group")
            keys = {(c.table, c.name) for c in group.find_all(exp.Column)} if group else set()
            return (node.table, node.name) in keys
        p = p.parent
    return False


def check(sql: str, role: str, schema: dict[str, dict[str, str]], conn=None) -> Verdict:
    if role not in ROLES:
        raise Denied(f"unknown role {role}")
    rules = ROLES[role]

    if _FILE_FUNCS.search(sql):
        raise Denied("queries may not read files, install extensions or reach outside the warehouse")

    try:
        statements = [s for s in sqlglot.parse(sql, dialect="duckdb") if s is not None]
    except sqlglot.errors.ParseError as e:
        raise Denied(f"could not parse SQL: {str(e)[:200]}")
    if len(statements) != 1:
        raise Denied("exactly one SELECT statement is allowed")
    tree = statements[0]
    if not isinstance(tree, (exp.Select, exp.Union, exp.Except, exp.Intersect)):
        raise Denied("only read-only SELECT queries are allowed")
    if any(tree.find(t) for t in _FORBIDDEN):
        raise Denied("only read-only SELECT queries are allowed")

    known = {t.lower() for t in schema}
    for table in tree.find_all(exp.Table):
        if table.name and table.name.lower() not in known and not table.find_ancestor(exp.CTE):
            cte_names = {c.alias.lower() for c in tree.find_all(exp.CTE)}
            if table.name.lower() not in cte_names:
                raise Denied(f"unknown table {table.name}")

    try:
        tree = qualify(tree, schema=schema, dialect="duckdb", validate_qualify_columns=False)
    except Exception as e:
        raise Denied(f"could not resolve columns: {str(e)[:200]}")

    # Execute the query as written. The qualified tree exists only to resolve
    # columns for checking; its regenerated SQL is not guaranteed equivalent
    # (qualify can leak CTE aliases into outer scopes), and running it turned
    # valid agent queries into binder errors.
    verdict = Verdict(sql=sql.strip().rstrip(";"))
    for table, column, node in _referenced_columns(tree):
        verdict.tables.add(table)
        verdict.columns.add((table, column))
        if not rules["pii"] and column in PII_COLUMNS.get(table, set()):
            raise Denied(f"role {role} may not access personal data {table}.{column} "
                         "in any part of a query")
        if column in SENSITIVE_COLUMNS.get(table, set()):
            if rules["sensitive"] == "none":
                raise Denied(f"role {role} may not access sensitive attribute {table}.{column}")
            if rules["sensitive"] == "aggregate" and not _inside_aggregate_or_group(node):
                raise Denied(f"role {role} may use {table}.{column} only in aggregates or GROUP BY")

    if conn is not None:
        verdict.estimated_rows = estimate_rows(conn, verdict.sql)
        if verdict.estimated_rows and verdict.estimated_rows > MAX_ESTIMATED_ROWS:
            raise Denied(f"estimated {verdict.estimated_rows:,} intermediate rows exceeds budget "
                         f"{MAX_ESTIMATED_ROWS:,}; add filters or aggregate earlier")
    return verdict


def estimate_rows(conn, sql: str) -> int | None:
    """Largest intermediate result the planner expects - catches cross joins before they run.

    DuckDB attaches estimates to scans and joins but not to CROSS_PRODUCT nodes,
    so a cross product is estimated as the product of its inputs. Without that,
    the most dangerous query shape is exactly the one that reports no size.
    """
    import json

    try:
        raw = conn.execute(f"EXPLAIN (FORMAT JSON) {sql}").fetchall()[0][-1]
        root = json.loads(raw)
    except Exception:
        return None
    nodes = root if isinstance(root, list) else [root]
    worst = 0

    def walk(n) -> int:
        nonlocal worst
        kids = [walk(c) for c in n.get("children", [])]
        est = n.get("extra_info", {}).get("Estimated Cardinality")
        if isinstance(est, str):
            est = int(est.replace(",", "")) if est.replace(",", "").isdigit() else None
        est = est if isinstance(est, int) else max(kids, default=0)
        # Only unconditioned products count toward the budget. Ordinary join
        # estimates are too noisy to gate on - DuckDB estimated 178M rows for a
        # normal join to a 50-row lookup table and blocked a legitimate query.
        if n.get("name") in ("CROSS_PRODUCT", "NESTED_LOOP_JOIN", "BLOCKWISE_NL_JOIN") and kids:
            product = 1
            for k in kids:
                product *= max(k, 1)
            worst = max(worst, product)
        return est

    for n in nodes:
        walk(n)
    return worst or None

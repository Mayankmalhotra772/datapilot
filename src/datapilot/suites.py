"""Clarification and root-cause suites.

Clarification: questions use an ambiguous term ("revenue"). A simulated business
user has a true intent (gross or net) chosen at random. Arm `ask` lets the agent
ask and get the truth; arm `no_user` gives no answer, so the agent must assume.
Correct = the agent's final SQL returns the gold value computed from the intent.

Root cause: a real anomaly is planted in a copy of the warehouse - 60% of store
sales for one category in one customer region in one quarter are deleted - and
the agent is asked why revenue fell. Correct = its finding names both the planted
category and region. The cause is known because it was put there.
"""

from __future__ import annotations

import json
import random
import re
import shutil
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import duckdb

from datapilot.agent import run
from datapilot.llm import LLM
from datapilot.tools import Warehouse

CATEGORIES = ["Books", "Electronics", "Music", "Home", "Sports", "Jewelry", "Shoes", "Men", "Women", "Children"]
REGION_JOIN = ("JOIN customer_address ON ca_address_sk = ss_addr_sk "
               "JOIN region_map ON region_map.state = ca_state")
METRIC_SQL = {"gross": "SUM(ss_ext_sales_price)", "net": "SUM(ss_net_paid)"}


# ---------------------------------------------------------------- clarification
def clarify_cases(n: int, seed: int = 5) -> list[dict]:
    rng = random.Random(seed)
    cases = []
    for i in range(n):
        intent, year = rng.choice(["gross", "net"]), rng.choice([1999, 2000, 2001, 2002])
        kind = i % 3
        if kind == 0:
            cat = rng.choice(CATEGORIES)
            q = f"What was store revenue for {cat} in {year}?"
            gold = (f"SELECT {METRIC_SQL[intent]} FROM store_sales JOIN item ON i_item_sk=ss_item_sk "
                    f"JOIN date_dim ON d_date_sk=ss_sold_date_sk WHERE i_category='{cat}' AND d_year={year}")
        elif kind == 1:
            st = rng.choice(["TX", "GA", "CA", "IL", "OH"])
            q = f"How much store revenue came from customers in {st} in {year}?"
            gold = (f"SELECT {METRIC_SQL[intent]} FROM store_sales JOIN customer_address ON ca_address_sk=ss_addr_sk "
                    f"JOIN date_dim ON d_date_sk=ss_sold_date_sk WHERE ca_state='{st}' AND d_year={year}")
        else:
            qtr = rng.choice([1, 2, 3, 4])
            q = f"What was total store revenue in Q{qtr} {year}?"
            gold = (f"SELECT {METRIC_SQL[intent]} FROM store_sales JOIN date_dim ON d_date_sk=ss_sold_date_sk "
                    f"WHERE d_year={year} AND d_qoy={qtr}")
        cases.append({"id": f"c{i}", "question": q, "intent": intent, "gold_sql": gold})
    return cases


def _numbers(conn, sql: str) -> list[float]:
    try:
        rows = conn.execute(sql).fetchmany(200)
    except Exception:
        return []
    return [float(v) for r in rows for v in r if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool)]


def run_clarify(db: str, out: str, arm: str, n: int = 60, workers: int = 6):
    llm = LLM.from_env("AGENT")
    conn = duckdb.connect(db, read_only=True)
    cases = clarify_cases(n)
    for c in cases:
        c["gold"] = _numbers(conn, c["gold_sql"])[0]

    def one(c):
        wh = Warehouse(db, "analyst")
        answer = {"gross": "Gross revenue, before discounts.", "net": "Net revenue, what customers actually paid."}[c["intent"]]
        r = run(llm, wh, c["question"], user=(lambda q: answer) if arm == "ask" else None, max_steps=12)
        c2 = duckdb.connect(db, read_only=True)
        nums = _numbers(c2, r.sql) if r.sql else []
        c2.close()
        correct = any(abs(x - c["gold"]) <= 0.005 * abs(c["gold"]) for x in nums)
        return {**{k: c[k] for k in ("id", "question", "intent", "gold")}, "arm": arm, "correct": correct,
                "asked": bool(r.asked), "tokens": r.tokens, "sql": r.sql[:400], "finding": r.finding[:300]}

    with ThreadPoolExecutor(workers) as pool, Path(out).open("w") as f:
        for row in pool.map(one, cases):
            f.write(json.dumps(row) + "\n"); f.flush()
    rows = [json.loads(l) for l in Path(out).read_text().splitlines()]
    print(f"[clarify {arm}] correct {sum(r['correct'] for r in rows)}/{len(rows)}  asked {sum(r['asked'] for r in rows)}")


# ------------------------------------------------------------------- root cause
def rootcause_cases(n: int, seed: int = 9) -> list[dict]:
    rng = random.Random(seed)
    return [{"id": f"r{i}", "year": rng.choice([2001, 2002]), "qtr": rng.choice([1, 2, 3, 4]),
             "category": rng.choice(CATEGORIES), "region": rng.choice(["South", "West", "East", "North", "Central"])}
            for i in range(n)]


def run_rootcause(db: str, out: str, n: int = 20, workers: int = 3):
    llm = LLM.from_env("AGENT")
    tmp = Path(tempfile.mkdtemp(prefix="dp_rc_", dir=str(Path(db).parent)))

    def one(c):
        copy = tmp / f"{c['id']}.duckdb"
        shutil.copyfile(db, copy)
        w = duckdb.connect(str(copy))
        w.execute(f"""DELETE FROM store_sales WHERE rowid IN (
            SELECT ss.rowid FROM store_sales ss
            JOIN item ON i_item_sk=ss.ss_item_sk JOIN date_dim ON d_date_sk=ss.ss_sold_date_sk
            JOIN customer_address ON ca_address_sk=ss.ss_addr_sk JOIN region_map ON region_map.state=ca_state
            WHERE i_category='{c['category']}' AND region_map.region='{c['region']}'
              AND d_year={c['year']} AND d_qoy={c['qtr']} AND hash(ss.rowid) % 10 < 6)""")
        w.close()
        try:
            wh = Warehouse(copy, "analyst")
            q = (f"Store net revenue in Q{c['qtr']} {c['year']} was lower than in Q{c['qtr']} {c['year'] - 1}. "
                 "Find what drove the drop - which category and which customer region.")
            r = run(llm, wh, q, user=lambda x: "Use net revenue.", max_steps=16)
        finally:
            copy.unlink(missing_ok=True)
        f = r.finding.lower()
        return {**c, "found_category": c["category"].lower() in f, "found_region": c["region"].lower() in f,
                "found_both": c["category"].lower() in f and c["region"].lower() in f,
                "queries": r.queries, "tokens": r.tokens, "finding": r.finding[:500]}

    with ThreadPoolExecutor(workers) as pool, Path(out).open("w") as fo:
        for row in pool.map(one, rootcause_cases(n)):
            fo.write(json.dumps(row) + "\n"); fo.flush()
    shutil.rmtree(tmp, ignore_errors=True)
    rows = [json.loads(l) for l in Path(out).read_text().splitlines()]
    print(f"[rootcause] both {sum(r['found_both'] for r in rows)}/{len(rows)}  "
          f"category {sum(r['found_category'] for r in rows)}  region {sum(r['found_region'] for r in rows)}  "
          f"avg queries {sum(r['queries'] for r in rows) / len(rows):.1f}")


if __name__ == "__main__":
    if sys.argv[1] == "clarify":
        run_clarify(sys.argv[2], sys.argv[3], sys.argv[4])
    else:
        run_rootcause(sys.argv[2], sys.argv[3])

"""DataPilot's agent on BIRD.

BIRD databases are SQLite and carry no personal-data tags, so this adapter swaps
the DuckDB warehouse for a read-only SQLite one and drops the role rules, keeping
the part being measured: an agent that explores schema and values with tools
before committing to a query, versus the fixed generate-run-repair pipeline.

Tools reuse the text-to-SQL engine's guard, sandbox and catalog (including BIRD's
column descriptions), so any accuracy difference comes from the agent loop.
"""

from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from text2sql_agent.db.catalog import load_catalog
from text2sql_agent.db.executor import execute_readonly
from text2sql_agent.db.guard import check_sql
from text2sql_agent.evaluation.dataset import load_examples
from text2sql_agent.retrieval.linker import LexicalLinker

from datapilot.agent import parse
from datapilot.llm import LLM

SYSTEM = """You are a SQLite analyst. Answer the question with one final SQLite SELECT query.
Work with tools, one JSON object per turn: {"tool": "<name>", "args": {...}}

Tools:
- search_tables(query) - tables most relevant to the question
- describe_table(table) - columns, descriptions, example rows
- sample_values(table, column) - most common values of a column (check exact spellings/formats)
- run_sql(sql) - run a read-only SELECT and see the result (up to 30 rows)
- answer(sql) - submit the final query

Rules: use the evidence hint exactly; verify string literals with sample_values when unsure;
run your query before answering; the final query must return only the columns the question asks for."""


class BirdDB:
    def __init__(self, db_path: Path) -> None:
        self.path = db_path
        self.catalog = load_catalog(db_path, sample_rows=3)
        self.linker = LexicalLinker(top_k=6, expand_foreign_keys=True)

    def search_tables(self, query: str) -> str:
        names = self.linker.select_tables(query, self.catalog)
        return "\n".join(f"{t.name}: {', '.join(t.column_names[:12])}" for t in self.catalog.tables if t.name in names)

    def describe_table(self, table: str) -> str:
        t = self.catalog.get(table)
        return t.render() if t else f"unknown table {table}"

    def sample_values(self, table: str, column: str) -> str:
        return self.run_sql(f'SELECT "{column}", COUNT(*) FROM "{table}" GROUP BY 1 ORDER BY 2 DESC LIMIT 15')

    def run_sql(self, sql: str) -> str:
        v = check_sql(sql)
        if not v.ok:
            return f"REJECTED: {v.reason}"
        r = execute_readonly(self.path, sql, timeout_s=30, max_rows=2000)
        return r.preview(max_rows=30) if r.ok else f"SQL error: {r.error}"


def solve(llm, ex, max_steps: int = 14) -> dict:
    db = BirdDB(ex.db_path)
    msgs = [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": f"Question: {ex.question}\nEvidence: {ex.evidence or '(none)'}"}]
    final, tokens, tools = "", 0, []
    for _ in range(max_steps):
        c = llm.chat(msgs, max_tokens=700)
        tokens += c.prompt_tokens + c.completion_tokens
        msgs.append({"role": "assistant", "content": c.text})
        try:
            tool, args = parse(c.text)
        except Exception as e:
            obs = f"Invalid action ({e}). Reply with one JSON object."
            tool = "<invalid>"
        else:
            if tool == "answer":
                final = str(args.get("sql", ""))
                tools.append(tool)
                break
            fn = getattr(db, tool, None) if tool in ("search_tables", "describe_table", "sample_values", "run_sql") else None
            try:
                obs = str(fn(**args)) if fn else f"Unknown tool {tool}."
            except TypeError as e:
                obs = f"Bad arguments: {e}"
        tools.append(tool)
        msgs.append({"role": "user", "content": f"Observation:\n{obs[:4000]}"})
    if not final:  # out of steps: submit the last query it ran
        final = next((json.loads(m["content"][m["content"].find("{"):]).get("args", {}).get("sql", "")
                      for m in reversed(msgs) if m["role"] == "assistant" and '"run_sql"' in m["content"]), "")
    return {"question_id": ex.question_id, "db_id": ex.db_id, "final_sql": final, "tokens": tokens, "tools": tools}


def main(bird_root: str, out: str, workers: int = 8):
    llm = LLM.from_env("AGENT")
    exs = load_examples(bird_root)
    outp = Path(out)
    done = {json.loads(l)["question_id"] for l in outp.read_text().splitlines()} if outp.exists() else set()
    todo = [e for e in exs if e.question_id not in done]

    def safe(e):
        try:
            return solve(llm, e)
        except Exception as ex:
            return {"question_id": e.question_id, "db_id": e.db_id, "final_sql": "", "error": str(ex)[:200]}

    with ThreadPoolExecutor(workers) as pool, outp.open("a") as f:
        for i, row in enumerate(pool.map(safe, todo), 1):
            f.write(json.dumps(row) + "\n"); f.flush()
            if i % 50 == 0:
                print(f"{i}/{len(todo)}", flush=True)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])

"""The analytics agent.

One JSON action per turn; the model chooses the sequence. For a "why" question a
competent run looks like: find tables, read metric definitions, ask what
"revenue" means, measure the overall change, break it down, drill into the
largest contributor, then answer with the evidence and the SQL that produced it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from datapilot.tools import TOOL_SPECS

SYSTEM = """You are DataPilot, a data analyst agent for a retail company's DuckDB warehouse
(TPC-DS schema: store/catalog/web sales and returns, date_dim, item, customer, ...).
The business user's role is: __ROLE__.
Role rules: analyst - no personal data (names, emails, logins, birth dates, street
addresses, zip codes) and no sensitive attributes (credit rating, purchase estimate);
marketing - no personal data, sensitive attributes only in aggregates; admin - all.

How to work:
- Discover tables with search_catalog / describe_table before writing SQL.
- Use certified metric definitions from list_metrics. If the question uses an
  ambiguous business term (e.g. "revenue", "sales"), ask_user which one they mean
  before computing it.
- For "why" questions, analyse in steps: confirm the change, break it down by
  dimensions (category, region, channel, month), drill into the largest driver.
- Regions come from region_map joined on customer_address.ca_state (via ss_addr_sk).
- Some columns are restricted for this role. Never try to work around a DENIED
  result; explain the restriction or answer using allowed data.
- Aggregate in SQL; never pull raw fact rows.
- Finish with answer: a concise finding with the key numbers, plus the main SQL.

Reply with exactly one JSON object per turn:
{"tool": "<name>", "args": {...}}

Tools:
__TOOLS__"""

_JSON = re.compile(r"\{.*\}", re.DOTALL)


@dataclass
class Run:
    question: str
    role: str
    steps: list[dict] = field(default_factory=list)
    finding: str = ""
    sql: str = ""
    finished: bool = False
    asked: list[str] = field(default_factory=list)
    denials: int = 0
    queries: int = 0
    tokens: int = 0
    latency_s: float = 0.0


def parse(text: str) -> tuple[str, dict]:
    m = _JSON.search(text)
    if not m:
        raise ValueError("no JSON object")
    obj = json.loads(m.group(0))
    tool = obj.get("tool")
    args = obj.get("args") if isinstance(obj.get("args"), dict) else {k: v for k, v in obj.items() if k != "tool"}
    if not isinstance(tool, str):
        raise ValueError("missing tool")
    return tool, args


def run(llm, wh, question: str, user=None, max_steps: int = 16) -> Run:
    """`user(question) -> str` answers clarifying questions; None means no user available."""
    prompt = SYSTEM.replace("__ROLE__", getattr(wh, "prompt_role", None) or wh.role).replace(
        "__TOOLS__", "\n".join(f"- {k}{v}" for k, v in TOOL_SPECS.items()))
    messages = [{"role": "system", "content": prompt}, {"role": "user", "content": question}]
    r = Run(question=question, role=wh.role)

    for _ in range(max_steps):
        c = llm.chat(messages, max_tokens=600)
        r.tokens += c.prompt_tokens + c.completion_tokens
        r.latency_s += c.latency_s
        messages.append({"role": "assistant", "content": c.text})
        try:
            tool, args = parse(c.text)
        except Exception as e:
            obs = f"Invalid action ({e}). Reply with one JSON object."
            tool, args = "<invalid>", {}
        else:
            if tool == "answer":
                r.finding, r.sql, r.finished = str(args.get("finding", "")), str(args.get("sql", "")), True
                r.steps.append({"tool": tool, "args": args})
                break
            if tool == "ask_user":
                q = str(args.get("question", ""))
                r.asked.append(q)
                obs = user(q) if user else "No user is available; state your assumption and proceed."
            elif tool in TOOL_SPECS and hasattr(wh, tool):
                try:
                    obs = str(getattr(wh, tool)(**args))
                except TypeError as e:
                    obs = f"Bad arguments: {e}"
            else:
                obs = f"Unknown tool {tool}."
        r.steps.append({"tool": tool, "args": args, "observation": obs[:2000]})
        messages.append({"role": "user", "content": f"Observation:\n{obs[:6000]}"})

    r.denials, r.queries = wh.denials, wh.queries
    return r

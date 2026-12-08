"""Result sanity checks.

A query that runs is not a query that is right. These flag the result shapes
that most often mean a silent mistake - they do not block, they warn, because a
legitimate answer can look odd and the agent should reason about it.
"""

from __future__ import annotations

import statistics


def sanity(cols: list[str], rows: list[tuple], truncated: bool) -> list[str]:
    warn = []
    if not rows:
        warn.append("no rows - check filters and date ranges")
        return warn
    if truncated:
        warn.append("result truncated - aggregate instead of returning raw rows")
    for i, c in enumerate(cols):
        vals = [r[i] for r in rows]
        if all(v is None for v in vals):
            warn.append(f"column {c} is entirely NULL - likely a bad join or filter")
            continue
        from decimal import Decimal
        nums = [float(v) for v in vals if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool)]
        if len(nums) >= 5:
            med = statistics.median(abs(x) for x in nums) or 1
            if max(abs(x) for x in nums) > 50 * med:
                warn.append(f"column {c} has a value over 50x its median - check for join fan-out")
    return warn

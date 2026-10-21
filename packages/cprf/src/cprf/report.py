# SPDX-License-Identifier: LGPL-3.0-or-later
"""cprf report: aggregate samples per cell (mean, min-max, n, discarded) as markdown or CSV."""

from __future__ import annotations

import csv
import io
import statistics
from collections import defaultdict
from pathlib import Path

from cprf.results import read


def aggregate(path: Path) -> list[dict[str, object]]:
    groups: dict[tuple[str, str, str], list[tuple[float, bool]]] = defaultdict(list)
    for s in read(path):
        if s.metric in ("verify_clean", "manifest"):
            continue
        groups[(str(s.metadata.get("cell", "")), s.metric, s.unit)].append(
            (s.value, bool(s.metadata.get("discarded")))
        )
    rows: list[dict[str, object]] = []
    for (cell, metric, unit), vals in sorted(groups.items()):
        ok = [v for v, d in vals if not d]
        rows.append(
            {
                "cell": cell,
                "metric": metric,
                "unit": unit,
                "n": len(ok),
                "discarded": len(vals) - len(ok),
                "mean": statistics.fmean(ok) if ok else None,
                "min": min(ok) if ok else None,
                "max": max(ok) if ok else None,
            }
        )
    return rows


def render(path: Path, fmt: str = "markdown") -> str:
    rows = aggregate(path)
    cols = ["cell", "metric", "unit", "mean", "min", "max", "n", "discarded"]
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.DictWriter(buf, cols)
        w.writeheader()
        w.writerows(rows)
        return buf.getvalue()

    def fmtv(v: object) -> str:
        return f"{v:.4g}" if isinstance(v, float) else str(v)

    out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    out += ["| " + " | ".join(fmtv(r[c]) for c in cols) + " |" for r in rows]
    return "\n".join(out)

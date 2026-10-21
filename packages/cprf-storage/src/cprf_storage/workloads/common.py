# SPDX-License-Identifier: LGPL-3.0-or-later
"""Shared workload pieces: the sample row, the pre-run background check (CPU busy per vCPU from /proc/stat)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, NamedTuple

from cprf.host import Host


class Row(NamedTuple):
    metric: str
    value: float
    unit: str


@dataclass
class Result:
    """What one workload run produced: sample rows plus metadata (tool version, job parameters) for every row."""

    rows: list[Row]
    extra: dict[str, Any] = field(default_factory=dict)


def parse_json_block(text: str) -> Any:
    """The JSON document in a tool's stdout (fio and warp may print warnings before it)."""
    import json

    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON in the tool output: " + text[:200])
    return json.loads(text[start:])


def busy_per_vcpu(host: Host, seconds: int) -> float:
    """Busy share of all CPUs over a window (iowait counts as idle), read twice from /proc/stat."""
    out = host.sh(f"head -1 /proc/stat; sleep {int(seconds)}; head -1 /proc/stat").splitlines()

    def parse(line: str) -> tuple[float, float]:
        f = [float(x) for x in line.split()[1:9]]
        total = sum(f)
        return total, total - f[3] - f[4]  # idle, iowait

    t0, b0 = parse(out[0])
    t1, b1 = parse(out[1])
    return (b1 - b0) / (t1 - t0) if t1 > t0 else 0.0

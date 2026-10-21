# SPDX-License-Identifier: LGPL-3.0-or-later
"""Results: JSON Lines of PerfKit-style samples (metric, value, unit, metadata). Own part: a 40-line sink; the row shape is PerfKit's."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Sample:
    metric: str
    value: float
    unit: str
    metadata: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)


class Sink:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.rows: list[Sample] = []
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)

    def add(self, s: Sample) -> None:
        self.rows.append(s)
        if self.path:
            with self.path.open("a") as f:
                f.write(json.dumps(asdict(s), sort_keys=True) + "\n")

    def valid(self, test_id: str, metric: str) -> list[float]:
        return [
            r.value
            for r in self.rows
            if r.metric == metric and r.metadata.get("cell") == test_id and not r.metadata.get("discarded")
        ]


def read(path: Path) -> list[Sample]:
    return [Sample(**json.loads(line)) for line in path.read_text().splitlines() if line.strip()]

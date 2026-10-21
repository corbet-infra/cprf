# SPDX-License-Identifier: LGPL-3.0-or-later
"""One benchmark cell: pre-run background check with discard and retry, then record every row (same sample shape as cprf-network)."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from cprf.session import Cprf
from cprf.validity import background_ok, converged

from cprf_storage.model import Target
from cprf_storage.workloads.common import Result, busy_per_vcpu


def execute(
    cprf: Cprf, request: pytest.FixtureRequest, t: Target, fn: Callable[[], Result], attempts: int = 4
) -> None:
    p = cprf.profile
    cell = cprf.meta(request)["cell"]
    first = next((r.metric for r in cprf.sink.rows if r.metadata.get("cell") == cell), None)
    if first and converged(cprf.sink.valid(cell, first), p):
        pytest.skip("converged")
    for attempt in range(attempts):
        busy = busy_per_vcpu(t.host, p.bg_seconds)
        ok, why = background_ok(busy, 0.0, 0.0, p)
        if not ok:
            cprf.record(
                request,
                "background_busy",
                busy,
                "cpu/vcpu",
                **t.meta(),
                discarded=True,
                reason=why,
                attempt=attempt,
            )
            continue
        res = fn()
        for row in res.rows:
            cprf.record(
                request,
                row.metric,
                row.value,
                row.unit,
                **t.meta(),
                **res.extra,
                bg_busy=busy,
                attempt=attempt,
            )
        return
    pytest.fail(f"no quiet host in {attempts} attempts")

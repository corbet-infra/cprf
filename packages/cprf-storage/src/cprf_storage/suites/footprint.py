# SPDX-License-Identifier: LGPL-3.0-or-later
"""What each stack costs: per host, the memory peak and current memory of its units (systemd's accounting of the cgroup) and the CPU
seconds they used so far. It is marked cprf_last: cprf orders it behind every other test of the session
(the order of the modules on the command line and pytest-randomly's shuffle do not matter), so the peak covers the load."""

from __future__ import annotations

import pytest
from cprf.session import Cprf

from cprf_storage.model import q
from cprf_storage.stacks import Stack


@pytest.mark.cprf_last  # after every load cell of the session, whatever order pytest-randomly chose (O19)
def test_footprint(
    cprf: Cprf, request: pytest.FixtureRequest, storage_stacks: dict[str, Stack | str], stack_label: str
) -> None:
    st = storage_stacks.get(stack_label)
    if not isinstance(st, Stack):
        pytest.skip(f"{stack_label} unavailable: {st}")
    per_host: dict[str, dict[str, float]] = {}
    for role, (m, unit) in st.units.items():
        out = m.host.run(
            f"systemctl show -p MemoryPeak -p MemoryCurrent -p CPUUsageNSec {q(unit)}", check=False
        ).out
        vals = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        h = per_host.setdefault(m.name, {"memory_peak": 0.0, "memory_current": 0.0, "cpu_s": 0.0})
        for key, field, scale in (
            ("MemoryPeak", "memory_peak", 1 / 2**20),
            ("MemoryCurrent", "memory_current", 1 / 2**20),
            ("CPUUsageNSec", "cpu_s", 1e-9),
        ):
            v = vals.get(key, "")
            if v.isdigit():
                h[field] += int(v) * scale
        cprf.record(
            request,
            "unit_memory_peak",
            int(vals.get("MemoryPeak", "0") or 0) / 2**20 if vals.get("MemoryPeak", "").isdigit() else 0.0,
            "MiB",
            stack=stack_label,
            role=role,
            host=m.name,
        )
    for host, h in per_host.items():
        meta = {"stack": stack_label, "stack_kind": st.kind, "host": host, "stack_info": st.info}
        cprf.record(request, "stack_memory_peak", h["memory_peak"], "MiB", **meta)
        cprf.record(request, "stack_memory_current", h["memory_current"], "MiB", **meta)
        cprf.record(request, "stack_cpu", h["cpu_s"], "CPU-s", **meta)

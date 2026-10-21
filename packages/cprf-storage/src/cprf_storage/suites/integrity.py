# SPDX-License-Identifier: LGPL-3.0-or-later
"""Acked-write integrity over every configured target: write, optionally kill a named PID in the middle, verify every acknowledged write.
The ack log lives on the controller; a verify-only run against an old log is possible by setting --sto-integrity-count 0."""

from __future__ import annotations

from pathlib import Path

import pytest
from cprf.session import Cprf

from cprf_storage.disrupt import Disruption
from cprf_storage.integrity import AckLog, rows, store_for, verify_phase, write_phase
from cprf_storage.model import Refused, Target
from cprf_storage.stacks import Stack


def _disruption(cprf: Cprf, spec: str, stacks: dict[str, Stack | str], t: Target) -> Disruption | None:
    """HOST:PID:EXPECTED[:RESTART], or stack:NAME:ROLE: the main PID of that daemon of the stack, killed (SIGKILL) and started again
    with its own start command; it applies only to the targets on that stack."""
    if spec.startswith("stack:"):
        _, name, role = spec.split(":", 2)
        if t.info.get("stack") != name:
            return None
        st = stacks.get(name)
        if not isinstance(st, Stack):
            raise Refused(f"stack {name} is not available: {st}")
        victim, main = st.main_pid(role)
        return Disruption(victim, main, st.binaries[role], st.starts[role], signal="KILL")
    host, pid, expect, *restart = spec.split(":", 3)
    return Disruption(cprf.host(host), int(pid), expect, restart[0] if restart else "")


def test_acked_writes_survive(
    cprf: Cprf,
    request: pytest.FixtureRequest,
    storage: dict[str, Target | str],
    storage_stacks: dict[str, Stack | str],
    target_label: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    t = storage[target_label]
    if isinstance(t, str):
        pytest.skip(f"{target_label} unavailable: {t}")
    cfg = request.config
    log_opt = cfg.getoption("sto_ack_log")
    log = AckLog(
        Path(log_opt) if log_opt else tmp_path_factory.mktemp("acks") / f"{cprf.run_id}-{target_label}.jsonl"
    )
    store = store_for(t, sync=cfg.getoption("sto_integrity_sync"))
    kill = cfg.getoption("sto_kill")
    disruption = _disruption(cprf, kill, storage_stacks, t) if kill else None
    run = write_phase(
        store,
        log,
        cfg.getoption("sto_integrity_count"),
        disruption,
        cfg.getoption("sto_kill_after"),
    )
    res = rows(len(log.read()), verify_phase(store, log))
    res.extra |= {
        "integrity_sync": cfg.getoption("sto_integrity_sync"),
        "integrity_failed_writes": run.failed,
        "disrupted": disruption is not None,
        "disruption": kill if disruption is not None else "",
    }
    for row in res.rows:
        cprf.record(request, row.metric, row.value, row.unit, **t.meta(), **res.extra)
    lost = next(r.value for r in res.rows if r.metric == "integrity_lost")
    assert lost == 0, f"{int(lost)} acknowledged writes lost or damaged: {res.extra['integrity_failures']}"

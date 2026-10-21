# SPDX-License-Identifier: LGPL-3.0-or-later
"""Acked-write integrity over every configured target: write, optionally kill a named PID in the middle, verify every acknowledged write.
The ack log lives on the controller; a verify-only run against an old log is possible by setting --sto-integrity-count 0."""

from __future__ import annotations

from pathlib import Path

import pytest
from cprf.session import Cprf

from cprf_storage.disrupt import Disruption
from cprf_storage.integrity import AckLog, rows, store_for, verify_phase, write_phase
from cprf_storage.model import Target


def _disruption(cprf: Cprf, spec: str) -> Disruption:
    host, pid, expect, *restart = spec.split(":", 3)
    return Disruption(cprf.host(host), int(pid), expect, restart[0] if restart else "")


def test_acked_writes_survive(
    cprf: Cprf,
    request: pytest.FixtureRequest,
    storage: dict[str, Target | str],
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
    run = write_phase(
        store,
        log,
        cfg.getoption("sto_integrity_count"),
        _disruption(cprf, kill) if kill else None,
        cfg.getoption("sto_kill_after"),
    )
    res = rows(len(log.read()), verify_phase(store, log))
    res.extra |= {
        "integrity_sync": cfg.getoption("sto_integrity_sync"),
        "integrity_failed_writes": run.failed,
        "disrupted": bool(kill),
    }
    for row in res.rows:
        cprf.record(request, row.metric, row.value, row.unit, **t.meta(), **res.extra)
    lost = next(r.value for r in res.rows if r.metric == "integrity_lost")
    assert lost == 0, f"{int(lost)} acknowledged writes lost or damaged: {res.extra['integrity_failures']}"

# SPDX-License-Identifier: LGPL-3.0-or-later
"""File and block workloads over every configured target: fio jobs, IOR, mdtest, juicefs bench. Matrix by parametrize; order by pytest-randomly."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial

import pytest
from cprf.session import Cprf

from cprf_storage.cell import execute
from cprf_storage.model import Target
from cprf_storage.plugin import Tools
from cprf_storage.workloads.common import Result
from cprf_storage.workloads.fio import FioParams, run_fio
from cprf_storage.workloads.ior import IorParams, run_ior, run_mdtest
from cprf_storage.workloads.jfsbench import JfsBenchParams, run_jfs_bench

EXTRA = ("ior", "mdtest", "juicefs-bench")


@pytest.mark.parametrize(
    "workload", ["seqread", "seqwrite", "randread4k", "randwrite4k", "randrw4k", "fsync4k", *EXTRA]
)
def test_cell(
    cprf: Cprf,
    request: pytest.FixtureRequest,
    storage: dict[str, Target | str],
    storage_tools: Tools,
    target_label: str,
    workload: str,
    rep: int,
) -> None:
    t = storage[target_label]
    if isinstance(t, str):
        pytest.skip(f"{target_label} unavailable: {t}")
    cfg = request.config
    if workload not in cfg.getoption("sto_jobs").split(","):
        pytest.skip("not selected by --sto-jobs")
    if t.object_store is not None:
        pytest.skip("object stores run in suites.objects")
    h, tools = t.host.name, storage_tools
    run: Callable[[], Result]
    if workload == "ior":
        run = partial(run_ior, t, tools.path(h, "ior"), IorParams())
    elif workload == "mdtest":
        run = partial(run_mdtest, t, tools.path(h, "mdtest"))
    elif workload == "juicefs-bench":
        run = partial(
            run_jfs_bench,
            t,
            tools.path(h, "juicefs"),
            JfsBenchParams(),
            cfg.getoption("sto_allow_drop_caches"),
        )
    else:
        fp = FioParams(
            size=cfg.getoption("sto_size"),
            runtime=cprf.profile.duration,
            direct=bool(t.info.get("direct", True)),
        )
        run = partial(run_fio, t, tools.path(h, "fio"), workload, fp)
    execute(cprf, request, t, run)

# SPDX-License-Identifier: LGPL-3.0-or-later
"""S3 workloads (warp) over every configured S3 target."""

from __future__ import annotations

import pytest
from cprf.session import Cprf

from cprf_storage.cell import execute
from cprf_storage.model import Target
from cprf_storage.plugin import Tools
from cprf_storage.workloads.warp import OPS, WarpParams, run_warp


@pytest.mark.parametrize("op", OPS)
def test_cell(
    cprf: Cprf,
    request: pytest.FixtureRequest,
    storage: dict[str, Target | str],
    storage_tools: Tools,
    target_label: str,
    op: str,
    rep: int,
) -> None:
    t = storage[target_label]
    if isinstance(t, str):
        pytest.skip(f"{target_label} unavailable: {t}")
    if t.object_store is None:
        pytest.skip("not an S3 target")
    if op not in request.config.getoption("sto_warp_ops").split(","):
        pytest.skip("not selected by --sto-warp-ops")
    warp = storage_tools.path(t.host.name, "warp")
    execute(
        cprf,
        request,
        t,
        lambda: run_warp(t, warp, WarpParams(op=op, duration=max(cprf.profile.duration, 10))),
    )

# SPDX-License-Identifier: LGPL-3.0-or-later
"""warp (put/get/mixed) and iperf3 against an external S3 endpoint ([stacks.NAME] kind = "external-s3", see cprf_storage.external):
single-client cells from the first client, and the same operation from all clients at once (per host and summed).
Run: pytest --pyargs cprf_storage.suites.external --sto-config <toml> [--sto-targets NAME]"""

from __future__ import annotations

import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from cprf.session import Cprf
from cprf.validity import background_ok

from cprf_storage.cell import execute
from cprf_storage.external import (
    Cell,
    Client,
    External,
    aggregate,
    parse_external,
    prepare,
    run_iperf_client,
    run_warp_client,
    sops_value,
    verify_clean_all,
)
from cprf_storage.model import Refused, Target
from cprf_storage.plugin import Tools, _externals
from cprf_storage.workloads.common import busy_per_vcpu
from cprf_storage.workloads.warp import WarpParams

Ready = dict[str, tuple[External, dict[str, Client]] | str]


@pytest.fixture(scope="session")
def externals(
    cprf: Cprf, storage_tools: Tools, pytestconfig: pytest.Config
) -> Iterator[dict[str, tuple[External, dict[str, Client]] | str]]:
    """label -> (config, clients prepared), or the reason it is unavailable. At the end every client's bucket is removed and a listing
    must show nothing of this run left (otherwise the session errors); the journal shreds the credential files afterwards."""
    out: dict[str, tuple[External, dict[str, Client]] | str] = {}
    for label, spec in _externals(pytestconfig).items():
        try:
            ext = parse_external(label, spec)
            ak = sops_value(ext.creds.sops, ext.creds.access)
            sk = sops_value(ext.creds.sops, ext.creds.secret)
            ca = Path(ext.ca_file).read_text() if ext.ca_file else ""
            clients = {
                h: prepare(
                    ext, cprf.host(h), cprf.journal(h), cprf.run_id, _tool(storage_tools, h), ak, sk, ca
                )
                for h in ext.clients
            }
            out[label] = (ext, clients)
        except (Refused, ValueError, OSError) as e:
            out[label] = str(e)
    yield out
    problems: list[str] = []
    for label, got in out.items():
        if not isinstance(got, str):
            ext, clients = got
            # all buckets of all clients go first, then one listing (O23)
            problems += [f"{label}: {x}" for x in verify_clean_all(ext, list(clients.values()), cprf.run_id)]
    assert not problems, f"external S3 not clean after the run: {problems}"


def _tool(tools: Tools, host: str):  # type: ignore[no-untyped-def]
    return lambda name: tools.path(host, name)


def _get(externals: Ready, label: str) -> tuple[External, dict[str, Client]]:
    got = externals[label]
    if isinstance(got, str):
        pytest.skip(f"{label} unavailable: {got}")
    return got


def _target(ext: External, c: Client) -> Target:
    return Target(ext.name, "external-s3", c.host, c.journal, info=ext.info())


def _duration(cprf: Cprf, request: pytest.FixtureRequest) -> int:
    return request.config.getoption("sto_ext_duration") or max(cprf.profile.duration, 10)


def _ops(request: pytest.FixtureRequest, op: str) -> None:
    if op not in request.config.getoption("sto_ext_ops").split(","):
        pytest.skip("not selected by --sto-ext-ops")


@pytest.mark.parametrize("op", ["put", "get", "mixed"])
def test_single(
    cprf: Cprf,
    request: pytest.FixtureRequest,
    externals: Ready,
    ext_cell: tuple[str, Cell],
    op: str,
    rep: int,
) -> None:
    label, cell = ext_cell
    ext, clients = _get(externals, label)
    _ops(request, op)
    c = clients[ext.clients[0]]
    p = WarpParams(
        op=op,
        duration=_duration(cprf, request),
        obj_size=cell.obj_size,
        concurrent=cell.concurrent,
        objects=ext.objects,
    )
    execute(cprf, request, _target(ext, c), lambda: run_warp_client(ext, c, p), attempts=4)


@pytest.mark.parametrize("op", ["put", "get", "mixed"])
def test_aggregate(
    cprf: Cprf,
    request: pytest.FixtureRequest,
    externals: Ready,
    ext_cell: tuple[str, Cell],
    op: str,
    rep: int,
) -> None:
    """The same warp operation from every client host at the same second (each into its own bucket)."""
    label, cell = ext_cell
    ext, clients = _get(externals, label)
    _ops(request, op)
    if len(clients) < 2:
        pytest.skip("aggregate needs at least two clients")
    p = WarpParams(
        op=op,
        duration=_duration(cprf, request),
        obj_size=cell.obj_size,
        concurrent=cell.concurrent,
        objects=ext.objects,
    )
    prof = cprf.profile
    with ThreadPoolExecutor(len(clients)) as pool:
        for attempt in range(4):
            busy = dict(
                zip(
                    clients,
                    pool.map(lambda c: busy_per_vcpu(c.host, prof.bg_seconds), clients.values()),
                    strict=True,
                )
            )
            bad = {
                h: why for h, b in busy.items() for ok, why in [background_ok(b, 0.0, 0.0, prof)] if not ok
            }
            if bad:
                cprf.record(
                    request,
                    "background_busy",
                    max(busy.values()),
                    "cpu/vcpu",
                    target=ext.name,
                    discarded=True,
                    reason=str(bad),
                    attempt=attempt,
                )
                continue
            start = int(time.time()) + 10  # every client waits for this second (clocks are NTP-synced)
            futs = {h: pool.submit(run_warp_client, ext, c, p, start) for h, c in clients.items()}
            per_host = {h: f.result() for h, f in futs.items()}
            common = {
                "target": ext.name,
                "target_kind": "external-s3",
                "target_info": ext.info(),
                "attempt": attempt,
            }
            for h, res in per_host.items():
                for row in res.rows:
                    cprf.record(
                        request,
                        row.metric,
                        row.value,
                        row.unit,
                        **common,
                        **res.extra,
                        scope="host",
                        bg_busy=busy[h],
                    )
            agg = aggregate(per_host)
            for row in agg.rows:
                cprf.record(
                    request,
                    row.metric,
                    row.value,
                    row.unit,
                    **common,
                    **agg.extra,
                    client_host="all",
                    bg_busy=max(busy.values()),
                )
            return
    pytest.fail("no quiet clients in 4 attempts")


def test_iperf3(
    cprf: Cprf, request: pytest.FixtureRequest, externals: Ready, ext_label: str, rep: int
) -> None:
    """TCP throughput from the first client to the operator's own iperf3 server (host:port in the config)."""
    ext, clients = _get(externals, ext_label)
    if not ext.iperf3:
        pytest.skip("no iperf3 = host:port in the config (the operator starts that server)")
    c = clients[ext.clients[0]]
    execute(
        cprf, request, _target(ext, c), lambda: run_iperf_client(ext, c, _duration(cprf, request)), attempts=4
    )

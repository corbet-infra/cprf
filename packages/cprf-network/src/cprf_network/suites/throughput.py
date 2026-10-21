# SPDX-License-Identifier: LGPL-3.0-or-later
"""Throughput, CPU-s/GB and latency under load for every candidate. One build at a time (see plugin.group); inside a variant the
cells are shuffled by pytest-randomly; repetitions stop when converged."""

from __future__ import annotations

import pytest
from cprf.session import Cprf
from cprf.validity import converged

from cprf_network.measure import Background, Link, metadata, run_once
from cprf_network.model import Candidate

TESTS = ["tcp_nup", "tcp_ndown", "rrul", "lat", "single", "pmtu", "tls", "ktls"]
QUICK = {"tcp_nup", "rrul"}
_BG: dict[str, Background] = {}  # one background sample per variant, dropped after an invalid run


@pytest.mark.parametrize("test", TESTS)
def test_cell(
    cprf: Cprf,
    request: pytest.FixtureRequest,
    link: Link,
    candidate: tuple[str, Candidate | str],
    test: str,
    rep: int,
) -> None:
    candidate_label, cand = candidate
    if isinstance(cand, str):
        pytest.skip(f"{candidate_label} infeasible: {cand}")
    p = cprf.profile
    if test not in request.config.getoption("net_tests").split(","):
        pytest.skip("not selected by --net-tests")
    if p.name == "quick" and test not in QUICK:
        pytest.skip("not in the quick profile")
    if test == "pmtu":  # the largest unfragmented packet the candidate claims must pass, with DF set
        hdr = 48 if cand.family == 6 else 28
        r0 = link.a.host.run(
            f"{cand.ns_prefix(1)}{link.a.tool('ping')} -M do -c 2 -W 2 -s {cand.mtu - hdr} {cand.targets[0]}",
            check=False,
        )
        cprf.record(
            request,
            "pmtu_ok",
            1.0 if r0.rc == 0 else 0.0,
            "bool",
            candidate=candidate_label,
            test=test,
            mtu=cand.mtu,
        )
        return
    if test == "single" and cand.spec.name not in ("plain", "mptcp"):
        pytest.skip("single-connection cells only for plain (reference) and mptcp")
    if test == "lat" and cand.spec.tunnels > 1:
        pytest.skip("idle latency does not depend on the tunnel count; measured at 1 tunnel")
    if test in ("tls", "ktls") and cand.spec.tunnels > 1:
        pytest.skip("TLS cells at 1 tunnel per NIC (the question is the TLS cost, not the tunnel count)")
    metric = (
        "throughput"
        if test in ("tcp_nup", "tcp_ndown", "rrul", "single", "tls", "ktls")
        else "latency_p99_us"
    )
    cell = cprf.meta(request)["cell"]
    if converged(cprf.sink.valid(cell, metric), p):
        pytest.skip("converged")
    for attempt in range(4):
        r = run_once(link, cand, test, link.flent_streams, p, _BG.get(candidate_label))
        if r.valid and r.bg is not None:
            _BG[candidate_label] = r.bg
        else:
            _BG.pop(candidate_label, None)
        extra = {
            **metadata(r),
            "candidate": candidate_label,
            "test": test,
            "discarded": not r.valid,
            "reason": r.reason,
            "attempt": attempt,
            "tuning": request.config.getoption("net_tuning"),
        }
        if test in ("tcp_nup", "tcp_ndown", "rrul", "single", "tls", "ktls"):
            cprf.record(request, "throughput", r.gbps, "Gbit/s", **extra)  # rrul: upload + download together
            if test == "rrul":
                cprf.record(request, "throughput_up", r.gbps_up, "Gbit/s", **extra)
                cprf.record(request, "throughput_down", r.gbps_down, "Gbit/s", **extra)
            cprf.record(request, "cpu_per_gb", r.cpu_s_gb, "CPU-s/GB", **extra)
        for k, v in r.lat.items():
            cprf.record(request, f"latency_{k}", v, "us" if k.endswith("_us") else "ms", **extra)
        if r.valid:
            return
    pytest.fail("no valid run in 4 attempts (background not quiet)")

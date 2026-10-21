# SPDX-License-Identifier: LGPL-3.0-or-later
"""One measured run of a cell: background check, workload and samplers in parallel, then the numbers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from cprf.validity import Profile, background_ok

from cprf_network import collect, workloads
from cprf_network.model import Candidate, Node


@dataclass
class Link:
    a: Node
    b: Node
    nics: list[str]
    flent_streams: int = 8


@dataclass
class Background:
    """The quiet state of both nodes before a variant's runs: sampled once per variant, reused until a run is invalid."""

    busy: float
    mbit: float
    idle: list[float]


@dataclass
class Run:
    valid: bool
    reason: str
    gbps: float = 0.0
    cpu_s_gb: float = 0.0
    busiest_core: float = 0.0
    wire_gbps: dict[str, float] = field(default_factory=dict)
    lat: dict[str, float] = field(default_factory=dict)
    retr: float = 0.0
    gbps_up: float = 0.0
    gbps_down: float = 0.0
    bg_busy: float = 0.0
    bg_mbit: float = 0.0
    bg: Background | None = None
    extra: dict[str, float] = field(default_factory=dict)  # per-node CPU, kTLS counters ...


def background(link: Link, p: Profile) -> Background:
    """Both nodes, nothing of ours running: busy cores per vCPU, NIC traffic, idle CPU-s per second (subtracted later)."""
    a, b, nics = link.a, link.b, link.nics
    with ThreadPoolExecutor(max_workers=2) as ex:
        bgs = list(ex.map(lambda n: collect.sample(n, [n.d(x) for x in nics], 0, p.bg_seconds), (a, b)))
    busy = max(
        collect.cpu_seconds(d) / p.bg_seconds / int(n.host.facts()["vcpu"])
        for d, n in zip(bgs, (a, b), strict=True)
    )
    return Background(
        busy,
        max(collect.nic_mbit(d, p.bg_seconds) for d in bgs),
        [collect.cpu_seconds(d) / p.bg_seconds for d in bgs],
    )


def _tls_stat(n: Node) -> dict[str, int]:
    """The kernel's kTLS counters (TlsTxSw: transmit contexts in software kTLS); empty without the tls module."""
    out = n.host.run("cat /proc/net/tls_stat 2>/dev/null", check=False).out
    return {k: int(v) for k, v in (line.split() for line in out.splitlines() if len(line.split()) == 2)}


def run_once(
    link: Link, cand: Candidate, test: str, streams: int, p: Profile, bg: Background | None = None
) -> Run:
    """test: tcp_nup | tcp_ndown | rrul | lat | iperf3_up | iperf3_down. `bg`: a background sample of this variant to
    reuse (taken here when absent)."""
    a, b, nics = link.a, link.b, link.nics
    dur = p.duration
    if test in workloads.TLS_PORTS:
        workloads.start_tls_servers(b, cand)
    tls0 = _tls_stat(b) if test in workloads.TLS_PORTS else {}
    if bg is None:
        bg = background(link, p)
    busy, bg_mbit, idle = bg.busy, bg.mbit, bg.idle
    with ThreadPoolExecutor(max_workers=16) as ex:
        # 2. the load plus samplers inside it
        win = dur - p.omit - 1
        sa = ex.submit(collect.sample, a, [a.d(x) for x in nics], p.omit + 1, win)
        sb = ex.submit(collect.sample, b, [b.d(x) for x in nics], p.omit + 1, win)
        jobs = []
        kind = "down" if test in ("tcp_ndown", "iperf3_down") else ("both" if test == "rrul" else "up")
        streams_per = max(1, streams // len(cand.targets))
        if test == "lat":
            jobs = [ex.submit(a.host.run, workloads.sockperf_cmd(a, cand, t, dur)) for t in cand.targets]
        elif test in workloads.TLS_PORTS:
            jobs = [
                ex.submit(
                    a.host.run,
                    workloads.tls_cmd(a, cand, t, workloads.TLS_PORTS[test], dur, streams_per),
                )
                for t in cand.targets
            ]
        elif test.startswith("iperf3") or test == "single":
            # single: exactly one connection (the reference for mptcp, which spreads one connection over both NICs)
            n = 1 if test == "single" else streams_per
            jobs = [
                ex.submit(
                    a.host.run,
                    workloads.iperf3_cmd(
                        a,
                        cand,
                        t,
                        5301 if cand.mptcp else 5201 + i,
                        dur,
                        n,
                        kind == "down",
                        skip=max(1, int(p.omit)),
                        mptcp=cand.mptcp,
                    ),
                )
                for i, t in enumerate(cand.targets[:1] if test == "single" else cand.targets)
            ]
        else:
            jobs = [
                ex.submit(
                    a.host.run,
                    workloads.flent_cmd(a, cand, test, t, dur, streams_per, f"{a.journal.dir}/flent{i}"),
                )
                for i, t in enumerate(cand.targets)
            ]
            if test == "rrul":
                jobs += [
                    ex.submit(a.host.run, workloads.sockperf_cmd(a, cand, t, dur - 2)) for t in cand.targets
                ]
        outs = [j.result().out for j in jobs]
        da, db = sa.result(), sb.result()
    mbit, mbit_up, mbit_down, retr, ping, lat = 0.0, 0.0, 0.0, 0.0, [], {}
    for o in outs:
        if test == "lat" or o.lstrip().startswith("sockperf"):
            lat.update(workloads.sockperf_parse(o))
        elif test in workloads.TLS_PORTS:
            mbit += workloads.tls_parse(o)
        elif test.startswith("iperf3") or test == "single":
            r = workloads.iperf3_parse(o)
            mbit += r["mbit"]
            retr += r["retr"]
        else:
            r2 = workloads.flent_parse(o, kind, p.omit)
            mbit += r2["mbit"]
            mbit_up += r2["up"]
            mbit_down += r2["down"]
            ping += r2["ping"]
    if ping:
        lat["icmp_p50_ms"] = workloads.percentile(ping, 50)
        lat["icmp_p99_ms"] = workloads.percentile(ping, 99)
    gb = mbit / 8000 * win
    cpu = (collect.cpu_seconds(da) - idle[0] * win) + (collect.cpu_seconds(db) - idle[1] * win)
    snd, sn = (
        (db, b) if kind == "down" else (da, a)
    )  # for rrul both ends send; the wire split is the client's
    wire = {n: snd.get(f"{sn.d(n)}.tx_bytes", 0) * 8 / win / 1e9 for n in nics}
    ok, why = background_ok(busy, bg_mbit, mbit, p)
    cpu_a = collect.cpu_seconds(da) - idle[0] * win
    cpu_b = collect.cpu_seconds(db) - idle[1] * win
    extra = {"cpu_s_gb_client": cpu_a / gb, "cpu_s_gb_server": cpu_b / gb} if gb > 0 else {}
    if tls0:
        tls1 = _tls_stat(b)
        extra["ktls_tx_sw"] = float(tls1.get("TlsTxSw", 0) - tls0.get("TlsTxSw", 0))
    return Run(
        valid=ok,
        reason=why,
        gbps=mbit / 1000,
        cpu_s_gb=cpu / gb if gb > 0 else 0.0,
        busiest_core=max(collect.busiest_core(da, win), collect.busiest_core(db, win)),
        wire_gbps=wire,
        lat=lat,
        retr=retr,
        gbps_up=mbit_up / 1000,
        gbps_down=mbit_down / 1000,
        bg_busy=busy,
        bg_mbit=bg_mbit,
        bg=bg,
        extra=extra,
    )


def metadata(r: Run) -> dict[str, Any]:
    return {
        "wire_gbps": r.wire_gbps,
        "busiest_core": round(r.busiest_core, 3),
        "bg_busy_per_vcpu": round(r.bg_busy, 3),
        "bg_mbit": round(r.bg_mbit, 2),
        "retr": r.retr,
        **{k: round(v, 3) for k, v in r.extra.items()},
    }

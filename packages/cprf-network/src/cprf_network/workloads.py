# SPDX-License-Identifier: LGPL-3.0-or-later
"""Workloads: ready-made engines (iperf3, flent/netperf, sockperf) run on the client node; parsing only."""

from __future__ import annotations

import gzip
import json
import re
from typing import Any

from cprf_network.model import Candidate, Node

IPERF_PORTS = range(5201, 5209)
SOCKPERF_PORT = 11111


def start_servers(b: Node, cand: Candidate) -> None:
    """netserver (flent), iperf3 (8 ports) and sockperf in the candidate's server namespace, once per namespace."""
    key = cand.server_ns or "-"
    if key in b.servers:
        return
    b.servers.add(key)
    p = cand.ns_prefix(2)
    ns = cand.server_ns or "host"
    six = cand.family == 6
    b.daemon(f"netserver-{ns}", f"{p}{b.tool('netserver')} -D -p 12865{' -6' if six else ''}", "netserver")
    for port in IPERF_PORTS:
        b.daemon(f"iperf3-{ns}-{port}", f"{p}{b.tool('iperf3')} -s -p {port}", "iperf3")
    b.daemon(
        f"sockperf-{ns}",
        f"{p}{b.tool('sockperf')} server -p {SOCKPERF_PORT}{' -i ::' if six else ''}",
        "sockperf",
    )


def iperf3_cmd(
    a: Node,
    cand: Candidate,
    target: str,
    port: int,
    dur: int,
    streams: int,
    reverse: bool,
    skip: int = 2,
    mptcp: bool = False,
) -> str:
    flags = ("-R " if reverse else "") + ("-m " if mptcp else "")
    return f"{cand.ns_prefix(1)}{a.tool('iperf3')} -c {target} -p {port} -t {dur} -O {skip} -P {streams} {flags}-J"


def iperf3_parse(out: str) -> dict[str, float]:
    j = json.loads(out)
    return {
        "mbit": j["end"]["sum_received"]["bits_per_second"] / 1e6,
        "retr": float(j["end"]["sum_sent"].get("retransmits", 0)),
    }


def flent_cmd(a: Node, cand: Candidate, test: str, target: str, dur: int, streams: int, workdir: str) -> str:
    """Runs flent (a pushed Nix package; Python only inside that closure), prints the data file as JSON on stdout. -d 1: the default delay adds 10 s."""
    fam = "-6" if cand.family == 6 else "-4"
    path = f"{a.tool('netperf_bin')}:{a.tool('ping_bin')}:$PATH"
    param = (
        ""
        if test == "rrul"
        else f" --test-parameter {'download' if test == 'tcp_ndown' else 'upload'}_streams={streams}"
    )
    return (
        f"mkdir -p {workdir} && {cand.ns_prefix(1)}env PATH={path} {a.tool('flent')} {test} -H {target} -l {dur} -d 1 {fam} -D {workdir}{param} -f summary >/dev/null 2>&1; "
        f"zcat $(ls -t {workdir}/*.flent.gz | head -1); rm -rf {workdir}"
    )


def _series_mean(j: dict[str, Any], kind: str, skip: float) -> float:
    pts = [
        (x, v)
        for x, v in zip(j["x_values"], j["results"].get(f"TCP {kind}load sum", []), strict=False)
        if v is not None
    ]
    if not pts:
        return 0.0
    t0 = pts[0][0]
    vals = [v for x, v in pts if x >= t0 + skip]
    return sum(vals) / len(vals) if vals else 0.0


def flent_parse(text: str | bytes, kind: str = "up", skip: float = 2.0) -> dict[str, Any]:
    """Mean of the '<kind>load sum' series after the first skip seconds of load (kind 'both' = upload + download, as in RRUL),
    plus the raw ICMP ping samples (ms). 'up' and 'down' are always returned."""
    if isinstance(text, bytes):
        text = gzip.decompress(text).decode() if text[:2] == b"\x1f\x8b" else text.decode()
    j = json.loads(text)
    up, down = _series_mean(j, "up", skip), _series_mean(j, "down", skip)
    mbit = up + down if kind == "both" else (up if kind == "up" else down)
    return {
        "mbit": mbit,
        "up": up,
        "down": down,
        "ping": [p["val"] for p in j.get("raw_values", {}).get("Ping (ms) ICMP", [])],
    }


def sockperf_cmd(a: Node, cand: Candidate, target: str, dur: int, mps: int = 2000) -> str:
    return f"{cand.ns_prefix(1)}{a.tool('sockperf')} under-load -i {target} -p {SOCKPERF_PORT} -t {dur} --mps {mps} --reply-every 1 2>&1"


def sockperf_parse(out: str) -> dict[str, float]:
    got: dict[str, float] = {}
    for key, pct in (("p50_us", "50.000"), ("p99_us", "99.000"), ("p999_us", "99.900")):
        m = re.search(rf"percentile {re.escape(pct)}\s*=\s*([0-9.]+)", out)
        if m:
            got[key] = float(m.group(1))
    return got


def percentile(values: list[float], pct: float) -> float:
    s = sorted(values)
    return s[int((len(s) - 1) * pct / 100)] if s else float("nan")

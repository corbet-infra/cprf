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
TLS_PORTS = {
    "tls": 8443,
    "ktls": 8444,
}  # the same nginx twice: TLS in user space, and kernel TLS (sendfile through kTLS)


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


_NGINX = """worker_processes auto; daemon off; pid {d}/nginx.pid; error_log {d}/error.log;
events {{}}
http {{
  access_log off; sendfile on; keepalive_requests 1000;
  server {{
    listen {listen} ssl; root {www};
    ssl_certificate {crt}; ssl_certificate_key {key}; ssl_protocols TLSv1.3;
    {ktls}
  }}
}}
"""


def start_tls_servers(b: Node, cand: Candidate) -> None:
    """nginx with a self-signed P-256 certificate serving a sparse file, on TLS_PORTS, once per server namespace."""
    key = "tls:" + (cand.server_ns or "-")
    if key in b.servers:
        return
    b.servers.add(key)
    # nginx's workers have no CAP_NET_ADMIN, so the kernel does not autoload the TLS ULP for them: without this module
    # 'Options KTLS' silently falls back to user-space TLS
    b.module("tls")
    ns = cand.server_ns or "host"
    d = f"{b.journal.dir}/tls-{ns}"  # key and certificate: private to root (nginx's master reads them)
    # the served file: outside the private journal directory, because the workers run unprivileged
    www = f"{b.journal.dir.rsplit('/', 1)[0]}-www/{b.journal.dir.rsplit('/', 1)[1]}-{ns}"
    b.step(
        f"mkdir -p -m 0755 {www} && truncate -s 16G {www}/big && chmod 0644 {www}/big && mkdir -p {d}",
        f"rm -f {www}/big; rmdir {www} {www.rsplit('/', 1)[0]} 2>/dev/null; true",
    )
    b.step(
        f"{b.tool('openssl')} req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 1 -subj /CN=cprf "
        f"-keyout {d}/tls.key -out {d}/tls.crt 2>/dev/null"
    )
    for name, port in TLS_PORTS.items():
        nd = f"{d}/{name}"
        listen = f"[::]:{port}" if cand.family == 6 else str(port)
        conf = _NGINX.format(
            d=nd,
            listen=listen,
            www=www,
            crt=f"{d}/tls.crt",
            key=f"{d}/tls.key",
            ktls="ssl_conf_command Options KTLS;" if name == "ktls" else "",
        )
        b.step(f"mkdir -p {nd} && cat > {nd}/nginx.conf <<'CONF'\n{conf}CONF")
        b.daemon(
            f"nginx-{ns}-{name}", f"{cand.ns_prefix(2)}{b.tool('nginx')} -p {nd} -c {nd}/nginx.conf", "nginx"
        )


def tls_cmd(a: Node, cand: Candidate, target: str, port: int, dur: int, streams: int) -> str:
    """`streams` parallel HTTPS downloads for `dur` seconds; one 'bytes seconds' line per download."""
    host = f"[{target}]" if ":" in target else target
    curl = (
        f"{a.tool('curl')} -sk --max-time {dur} -o /dev/null -w '%{{size_download}} %{{time_total}}\\n' "
        f"https://{host}:{port}/big"
    )
    return f"for i in $(seq {streams}); do {cand.ns_prefix(1)}{curl} & done; wait"


def tls_parse(out: str) -> float:
    """Mbit/s: the sum over the downloads of bytes / seconds."""
    total = 0.0
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and float(parts[1]) > 0:
            total += float(parts[0]) * 8 / float(parts[1]) / 1e6
    return total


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

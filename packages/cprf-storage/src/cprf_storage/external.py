# SPDX-License-Identifier: LGPL-3.0-or-later
"""External S3 stacks: an S3 endpoint cprf neither deploys nor can log into (example: VersityGW on a seedbox). Only the clients are ours.
Credentials come from a sops file on the controller and reach a client only through stdin into a 0600 file under /dev/shm; they are
never part of a command line (controller or client), a journal line or a result row. The file is shredded by the journal at teardown.

Config:  [stacks.seedbox]
         kind = "external-s3"
         endpoint = "https://185.148.0.193:4780"
         insecure = true                       # self-signed certificate, no verification (or: ca_file = "/path/ca.pem" to pin it)
         credentials = { sops = "~/agents/knowledge/secrets/x.yml", access = "vgw_access_key", secret = "vgw_secret_key" }
         clients = ["fra-01", "fra-02", "fra-03"]    # inventory hosts; the first one runs the single-client cells
         cells = [{ obj_size = "4MiB", concurrent = 16 }, { obj_size = "64KiB", concurrent = 32 }]   # the defaults
         iperf3 = "host:port"                  # optional; the operator starts the server"""

from __future__ import annotations

import json
import os
import re
import statistics
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlparse

from cprf.host import Host
from cprf.journal import Journal

from cprf_storage.model import Refused, q
from cprf_storage.workloads.common import Result, Row
from cprf_storage.workloads.warp import OPS, WarpParams, parse_warp

KIND = "external-s3"
DEFAULT_CELLS = ({"obj_size": "4MiB", "concurrent": 16}, {"obj_size": "64KiB", "concurrent": 32})
SHM = "/dev/shm"


@dataclass(frozen=True)
class Cell:
    obj_size: str
    concurrent: int

    @property
    def label(self) -> str:
        return f"{self.obj_size}x{self.concurrent}"


@dataclass(frozen=True)
class Credentials:
    sops: str
    access: str
    secret: str


@dataclass(frozen=True)
class External:
    name: str
    endpoint: str
    region: str
    tls: bool
    insecure: bool
    ca_file: str
    creds: Credentials
    clients: tuple[str, ...]
    cells: tuple[Cell, ...]
    iperf3: str
    objects: int
    bucket_prefix: str

    @property
    def host_port(self) -> str:
        return urlparse(self.endpoint).netloc

    def info(self) -> dict[str, Any]:
        """What goes into every row (no credentials)."""
        return {
            "endpoint": self.endpoint,
            "tls": self.tls,
            "insecure": self.insecure,
            "ca_pinned": bool(self.ca_file),
            "region": self.region,
            "clients": list(self.clients),
        }


def parse_external(name: str, spec: Mapping[str, Any]) -> External:
    if spec.get("kind") != KIND:
        raise ValueError(f"stack {name}: kind is not {KIND}")
    for key in ("endpoint", "credentials", "clients"):
        if key not in spec:
            raise ValueError(f"stack {name}: '{key}' is required")
    u = urlparse(spec["endpoint"])
    if u.scheme not in ("http", "https") or not u.netloc:
        raise ValueError(f"stack {name}: endpoint must be http(s)://host:port, got {spec['endpoint']!r}")
    tls = bool(spec.get("tls", u.scheme == "https"))
    if tls != (u.scheme == "https"):
        raise ValueError(f"stack {name}: tls = {tls} contradicts the scheme of {spec['endpoint']!r}")
    insecure, ca = bool(spec.get("insecure", False)), str(spec.get("ca_file", ""))
    if insecure and ca:
        raise ValueError(f"stack {name}: insecure and ca_file exclude each other")
    if (insecure or ca) and not tls:
        raise ValueError(f"stack {name}: insecure/ca_file need tls")
    c = spec["credentials"]
    if not {"sops", "access", "secret"} <= set(c):
        raise ValueError(f"stack {name}: credentials need sops, access and secret")
    clients = tuple(spec["clients"])
    if not clients or len(set(clients)) != len(clients):
        raise ValueError(f"stack {name}: clients must be a non-empty list without duplicates")
    cells = tuple(Cell(str(x["obj_size"]), int(x["concurrent"])) for x in spec.get("cells", DEFAULT_CELLS))
    if not cells or any(x.concurrent < 1 for x in cells):
        raise ValueError(f"stack {name}: cells need obj_size and concurrent >= 1")
    ip = str(spec.get("iperf3", ""))
    if ip and not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+:\d+", ip):
        raise ValueError(f"stack {name}: iperf3 must be host:port, got {ip!r}")
    return External(
        name,
        spec["endpoint"],
        str(spec.get("region", "us-east-1")),
        tls,
        insecure,
        ca,
        Credentials(str(c["sops"]), str(c["access"]), str(c["secret"])),
        clients,
        cells,
        ip,
        int(spec.get("objects", 500)),
        str(spec.get("bucket_prefix", "cprf")),
    )


# --- credentials: sops on the controller, stdin to the client ---------------------------------------------------------


def sops_value(file: str, key: str) -> str:
    """One value of a sops file. The key travels in argv, the value only on the pipe back."""
    p = subprocess.run(
        ["sops", "--decrypt", "--extract", json.dumps([key]), os.path.expanduser(file)],
        capture_output=True,
        text=True,
        check=False,
    )
    v = p.stdout.rstrip("\n")
    if p.returncode != 0 or not v or "\n" in v:
        raise Refused(f"sops could not give one non-empty value for {key} of {file}")
    return v


def env_lines(ext: External, ak: str, sk: str, ca_path: str = "") -> str:
    """The shell file the client sources: every tool's credential variables (warp, mc, aws)."""
    u = urlparse(ext.endpoint)
    alias = f"{u.scheme}://{quote(ak, safe='')}:{quote(sk, safe='')}@{u.netloc}"
    pairs = {
        "AWS_ACCESS_KEY_ID": ak,
        "AWS_SECRET_ACCESS_KEY": sk,
        "AWS_DEFAULT_REGION": ext.region,
        "WARP_ACCESS_KEY": ak,
        "WARP_SECRET_KEY": sk,
        "MC_HOST_cprf": alias,
    }
    if ca_path:
        pairs["SSL_CERT_FILE"] = ca_path
    return "".join(f"export {k}={q(v)}\n" for k, v in pairs.items())


@dataclass
class Client:
    """One client host prepared for the external endpoint."""

    host: Host
    journal: Journal
    dir: str
    env_file: str
    bucket: str
    warp: str
    mc: str
    iperf3: str = ""


def prepare(
    ext: External,
    host: Host,
    journal: Journal,
    run_id: str,
    tool: Callable[[str], str],
    ak: str,
    sk: str,
    ca_pem: str = "",
) -> Client:
    """Create the 0700 directory in /dev/shm and write the credential file (and pinned CA) from stdin; the undo is journaled first."""
    d = f"{SHM}/cprf-{run_id}-{ext.name}"
    env_file, ca_path = f"{d}/env", f"{d}/ca.pem"
    journal.step(
        f"mkdir -m 0700 {q(d)}",
        f"shred -u {q(env_file)} {q(ca_path)} 2>/dev/null; rm -f {q(env_file)} {q(ca_path)}; rmdir {q(d)}",
    )
    if ca_pem:
        host.run_stdin(f"umask 077 && cat > {q(ca_path)}", ca_pem)
    host.run_stdin(f"umask 077 && cat > {q(env_file)}", env_lines(ext, ak, sk, ca_path if ca_pem else ""))
    bucket = f"{ext.bucket_prefix}-{run_id}-{host.name}".lower().replace("_", "-")
    c = Client(
        host, journal, d, env_file, bucket, tool("warp"), tool("mc"), tool("iperf3") if ext.iperf3 else ""
    )
    # the bucket is created by warp; whatever happens, it is removed again (registered before it can exist)
    journal.undo(mc_cmd(ext, c, f"rb --force cprf/{q(bucket)} >/dev/null 2>&1; true"))
    return c


def mc_cmd(ext: External, c: Client, args: str) -> str:
    return f". {q(c.env_file)} && {q(c.mc)} {'--insecure ' if ext.insecure else ''}{args}"


def warp_cmd(ext: External, c: Client, p: WarpParams) -> str:
    bench = f"{c.dir}/warp-{p.op}"
    return (
        f". {q(c.env_file)} && {q(c.warp)} {p.op} --host {q(ext.host_port)} {'--tls ' if ext.tls else ''}"
        f"{'--insecure ' if ext.insecure else ''}--region {q(ext.region)} --bucket {q(c.bucket)} "
        f"--duration {p.duration}s --obj.size {q(p.obj_size)} --concurrent {p.concurrent} "
        f"{f'--objects {p.objects} ' if p.op != 'put' else ''}--benchdata {q(bench)} --json 2>/dev/null"
    )


def iperf_cmd(c: Client, target: str, duration: int) -> str:
    host, _, port = target.rpartition(":")
    return f"{q(c.iperf3)} -c {q(host.strip('[]'))} -p {int(port)} -t {int(duration)} -O 2 -J"


def parse_iperf(out: str) -> Result:
    j = json.loads(out)
    e = j["end"]
    return Result(
        [
            Row("iperf3_mbit", e["sum_received"]["bits_per_second"] / 1e6, "Mbit/s"),
            Row("iperf3_retr", float(e["sum_sent"].get("retransmits", 0)), "count"),
        ],
        {"workload": "iperf3"},
    )


def run_warp_client(ext: External, c: Client, p: WarpParams, start_at: int = 0) -> Result:
    """One warp run from one client. With `start_at` (epoch seconds) the client waits for that second first (aggregate cells)."""
    if p.op not in OPS:
        raise Refused(f"unknown warp operation {p.op}")
    c.journal.undo(f"rm -f {q(c.dir)}/warp-{p.op}.json.zst")
    wait = f"while [ $(date +%s) -lt {int(start_at)} ]; do sleep 0.1; done; " if start_at else ""
    res = parse_warp(c.host.run(wait + warp_cmd(ext, c, p)).out)
    res.extra |= {
        "warp_op": p.op,
        "warp_obj_size": p.obj_size,
        "warp_concurrent": p.concurrent,
        "client_host": c.host.name,
        "bucket": c.bucket,
    }
    return res


def run_iperf_client(ext: External, c: Client, duration: int) -> Result:
    res = parse_iperf(c.host.run(iperf_cmd(c, ext.iperf3, duration)).out)
    res.extra |= {"client_host": c.host.name, "iperf3_server": ext.iperf3}
    return res


_SUM = re.compile(r"^warp_\w+_(bw|ops|errors)$")


def aggregate(per_host: Mapping[str, Result]) -> Result:
    """Sum the clients' rows of one simultaneous run: bandwidth, ops and errors add up; avg/p50 latencies are the mean, p90/p99 the
    worst of the clients. Same metric names as a single run."""
    names: dict[str, str] = {}
    vals: dict[str, list[float]] = {}
    for r in per_host.values():
        for row in r.rows:
            names[row.metric] = row.unit
            vals.setdefault(row.metric, []).append(row.value)
    rows: list[Row] = []
    for m, v in vals.items():
        if _SUM.match(m):
            agg = sum(v)
        elif "_p90_" in m or "_p99_" in m:
            agg = max(v)
        else:
            agg = statistics.fmean(v)
        rows.append(Row(m, agg, names[m]))
    first = next(iter(per_host.values()))
    extra = {k: v for k, v in first.extra.items() if k not in ("client_host", "bucket")}
    return Result(
        rows, extra | {"scope": "aggregate", "client_hosts": sorted(per_host), "n_clients": len(per_host)}
    )


def leftovers(listing: str, prefix: str) -> list[str]:
    """Bucket names of an `mc ls cprf` listing that carry this run's prefix."""
    out = []
    for line in listing.splitlines():
        name = line.split()[-1].rstrip("/") if line.split() else ""
        if name.startswith(prefix):
            out.append(name)
    return out


def verify_clean_all(ext: External, clients: Sequence[Client], run_id: str) -> list[str]:
    """Remove EVERY client's bucket first (warp already removed its objects), then check by ONE listing, from the first client, that
    nothing of the run is left. A listing after each client's own removal sees the buckets of the clients not yet done and reports
    them as leftovers (run d2da9f, O23)."""
    if not clients:
        return []
    for c in clients:
        c.host.run(mc_cmd(ext, c, f"rb --force cprf/{q(c.bucket)} >/dev/null 2>&1; true"), check=False)
    first = clients[0]
    listing = first.host.run(mc_cmd(ext, first, "ls cprf"), check=False)
    if listing.rc != 0:
        return [f"listing failed on {first.host.name} (rc={listing.rc}): cannot confirm clean"]
    return leftovers(listing.out, f"{ext.bucket_prefix}-{run_id}".lower())


def verify_clean(ext: External, c: Client, run_id: str) -> list[str]:
    """verify_clean_all for one client."""
    return verify_clean_all(ext, [c], run_id)

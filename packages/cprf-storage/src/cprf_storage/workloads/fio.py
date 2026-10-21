# SPDX-License-Identifier: LGPL-3.0-or-later
"""fio: standard job files (package data, parametrised through the environment), JSON output parsed into samples."""

from __future__ import annotations

from dataclasses import dataclass
from importlib import resources
from typing import Any

from cprf_storage.model import Refused, Target, q
from cprf_storage.workloads.common import Result, Row, parse_json_block

JOBS = ("seqread", "seqwrite", "randread4k", "randwrite4k", "randrw4k", "fsync4k")
PCT = {"p50_us": "50.000000", "p99_us": "99.000000", "p999_us": "99.900000"}


@dataclass
class FioParams:
    size: str = "1G"
    runtime: int = 10
    ramp: int = 2
    ioengine: str = "libaio"
    direct: bool = True  # O_DIRECT keeps the page cache out of the number (drop_caches is a host-wide switch we never use)
    iodepth: int = 16


def job_text(name: str) -> str:
    if name not in JOBS:
        raise Refused(f"unknown fio job {name}; available: {', '.join(JOBS)}")
    return (resources.files("cprf_storage") / "jobs" / f"{name}.fio").read_text()


def _dir(d: dict[str, Any], name: str) -> list[Row]:
    ios = d["total_ios"]
    if not ios:
        return []
    clat = {float(k): v for k, v in d["clat_ns"].get("percentile", {}).items()}
    rows = [
        Row(f"fio_{name}_bw", d["bw_bytes"] / (1 << 20), "MiB/s"),
        Row(f"fio_{name}_iops", d["iops"], "iops"),
        Row(f"fio_{name}_lat_mean_us", d["lat_ns"]["mean"] / 1000, "us"),
    ]
    for label, key in PCT.items():
        if float(key) in clat:
            rows.append(Row(f"fio_{name}_lat_{label}", clat[float(key)] / 1000, "us"))
    return rows


def parse_fio(text: str, job: str) -> Result:
    d = parse_json_block(text)
    j = d["jobs"][0]
    if j.get("error"):
        raise RuntimeError(f"fio job {job} failed with error {j['error']}")
    rows = _dir(j["read"], "read") + _dir(j["write"], "write")
    sync = j.get("sync", {})
    if sync.get("total_ios"):
        p = {float(k): v for k, v in sync["lat_ns"].get("percentile", {}).items()}
        rows.append(Row("fio_fsync_lat_mean_us", sync["lat_ns"]["mean"] / 1000, "us"))
        if 99.0 in p:
            rows.append(Row("fio_fsync_lat_p99_us", p[99.0] / 1000, "us"))
    rows.append(Row("fio_cpu_pct", j["usr_cpu"] + j["sys_cpu"], "%"))
    opts = j.get("job options", {})
    extra = {
        "workload": "fio",
        "job": job,
        "fio_version": d.get("fio version", ""),
        "bs": opts.get("bs", ""),
        "rw": opts.get("rw", ""),
        "iodepth": opts.get("iodepth", ""),
    }
    return Result(rows, extra)


def run_fio(t: Target, fio: str, job: str, p: FioParams) -> Result:
    """Run one job against the target's file area or raw device. A raw device is only written when the target says it is scratch."""
    text = job_text(job)
    if t.device and not t.path:
        filename = t.device
    elif t.path:
        filename = f"{t.path}/fio-{job}.dat"
        t.journal.undo(f"rm -f {q(filename)}")
    else:
        raise Refused(f"target {t.name} has neither a path nor a device")
    jobf = f"{t.journal.dir}/{job}.fio"
    t.journal.undo(f"rm -f {q(jobf)}")
    t.host.run(f"cat > {q(jobf)} <<'CPRF_JOB_EOF'\n{text}CPRF_JOB_EOF")
    env = (
        f"FILENAME={q(filename)} SIZE={q(p.size)} RUNTIME={p.runtime} RAMP={p.ramp} "
        f"IOENGINE={q(p.ioengine)} DIRECT={int(p.direct)} IODEPTH={p.iodepth}"
    )
    out = t.host.run(f"{env} {q(fio)} --output-format=json {q(jobf)}").out
    res = parse_fio(out, job)
    res.extra |= {
        "fio_ioengine": p.ioengine,
        "fio_direct": p.direct,
        "fio_size": p.size,
        "fio_runtime": p.runtime,
    }
    return res

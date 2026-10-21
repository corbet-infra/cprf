# SPDX-License-Identifier: LGPL-3.0-or-later
"""warp (MinIO's S3 benchmark): run one operation against the run's bucket, parse the JSON report (--json) into samples.
Credentials reach warp through its environment (WARP_ACCESS_KEY / WARP_SECRET_KEY, loaded from the run's env file), never argv."""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Any

from cprf_storage.model import Refused, Target, q
from cprf_storage.workloads.common import Result, Row, parse_json_block

OPS = ("put", "get", "mixed", "delete", "list", "stat")


@dataclass
class WarpParams:
    op: str = "get"
    duration: int = 30
    obj_size: str = "1MiB"
    concurrent: int = 8
    objects: int = 500  # initial objects for get/stat/list/mixed


def _latencies(op: str, node: dict[str, Any]) -> list[Row]:
    reqs: list[dict[str, Any]] = []
    for lst in (node.get("requests_by_client") or {}).values():
        for r in lst:
            reqs.append(r.get("single_sized_requests") or r.get("multi_sized_requests") or {})
    reqs = [r for r in reqs if r]
    rows: list[Row] = []
    for key, label, agg in (
        ("dur_avg_millis", "avg", statistics.fmean),
        ("dur_median_millis", "p50", statistics.fmean),
        ("dur_90_millis", "p90", max),
        ("dur_99_millis", "p99", max),
    ):
        vals = [r[key] for r in reqs if key in r]
        if vals:
            rows.append(Row(f"warp_{op}_lat_{label}_ms", float(agg(vals)), "ms"))
    ttfb = [r["first_byte"] for r in reqs if r.get("first_byte")]
    for key, label, agg in (("median_millis", "p50", statistics.fmean), ("p99_millis", "p99", max)):
        vals = [f[key] for f in ttfb if key in f]
        if vals:
            rows.append(Row(f"warp_{op}_ttfb_{label}_ms", float(agg(vals)), "ms"))
    return rows


def parse_warp(text: str) -> Result:
    d = parse_json_block(text)
    rows: list[Row] = []
    for op, node in d["by_op_type"].items():
        o = op.lower()
        tp = node["throughput"]
        secs = tp["measure_duration_millis"] / 1000
        if secs <= 0:
            raise RuntimeError(f"warp {op}: empty measurement window")
        rows += [
            Row(f"warp_{o}_bw", tp["bytes"] / secs / (1 << 20), "MiB/s"),
            Row(f"warp_{o}_ops", tp["ops"] / secs, "ops/s"),
            Row(f"warp_{o}_errors", float(node["total_errors"]), "count"),
        ]
        rows += _latencies(o, node)
    return Result(rows, {"workload": "warp", "warp_commandline": d.get("commandline", "")})


def run_warp(t: Target, warp: str, p: WarpParams) -> Result:
    s3 = t.object_store
    if s3 is None:
        raise Refused(f"target {t.name} is not an S3 target")
    if p.op not in OPS:
        raise Refused(f"unknown warp operation {p.op}")
    bench = f"{t.journal.dir}/warp-{p.op}"
    t.journal.undo(f"rm -f {q(bench)}.json.zst")
    cmd = (
        f"{s3.env}{q(warp)} {p.op} --host {q(s3.host_port)} {'--tls' if s3.tls else ''} --region {q(s3.region)} "
        f"--bucket {q(s3.bucket)} --duration {p.duration}s --obj.size {q(p.obj_size)} --concurrent {p.concurrent} "
        f"{f'--objects {p.objects}' if p.op != 'put' else ''} --benchdata {q(bench)} --json 2>/dev/null"
    )
    res = parse_warp(t.host.run(cmd).out)
    res.extra |= {"warp_op": p.op, "warp_obj_size": p.obj_size, "warp_concurrent": p.concurrent}
    return res

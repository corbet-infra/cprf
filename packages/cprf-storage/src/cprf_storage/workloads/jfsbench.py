# SPDX-License-Identifier: LGPL-3.0-or-later
"""'juicefs bench' on a mounted path: JuiceFS's own big/small-file and operation-cost table, parsed into samples.
The tool drops the kernel page cache before it starts (drop_caches is host-wide), so it only runs when the caller allows that."""

from __future__ import annotations

import re
from dataclasses import dataclass

from cprf_storage.model import Refused, Target, q
from cprf_storage.workloads.common import Result, Row

ROW = re.compile(r"^\|\s*([A-Za-z ]+?)\s*\|\s*([\d.]+)\s+(\S+)\s*\|\s*([\d.]+)\s+(\S+)\s*\|\s*$")
UNITS = {"MiB/s": "MiB/s", "files/s": "files/s", "operations": "count"}
COST = {"s/file": "s", "ms/file": "ms", "ms/op": "ms"}


@dataclass
class JfsBenchParams:
    threads: int = 4
    big_file_mib: int = 256
    small_file_kib: int = 128
    small_file_count: int = 100


def parse_jfs_bench(text: str) -> Result:
    rows: list[Row] = []
    for line in text.splitlines():
        m = ROW.match(line)
        if not m or m.group(1) == "ITEM":
            continue
        item = re.sub(r"\W+", "_", m.group(1).lower())
        unit = UNITS.get(m.group(3))
        if unit:
            rows.append(Row(f"jfsbench_{item}", float(m.group(2)), unit))
        cost = COST.get(m.group(5))
        if cost:
            rows.append(Row(f"jfsbench_{item}_cost", float(m.group(4)), cost))
    if not rows:
        raise RuntimeError("no juicefs bench table in the output")
    return Result(rows, {"workload": "juicefs-bench"})


def run_jfs_bench(t: Target, juicefs: str, p: JfsBenchParams, allow_drop_caches: bool) -> Result:
    if not allow_drop_caches:
        raise Refused("juicefs bench drops the host's page cache; needs --sto-allow-drop-caches")
    if t.kind != "juicefs":
        raise Refused("juicefs bench runs on juicefs targets only")
    out = t.host.run(
        f"{q(juicefs)} bench {q(t.path)} -p {p.threads} --big-file-size {p.big_file_mib} "
        f"--small-file-size {p.small_file_kib} --small-file-count {p.small_file_count} --no-color 2>/dev/null"
    ).out
    res = parse_jfs_bench(out)
    res.extra |= {"jfsbench_threads": p.threads, "jfsbench_big_mib": p.big_file_mib}
    return res

# SPDX-License-Identifier: LGPL-3.0-or-later
"""IOR (bulk bandwidth, JSON summary) and mdtest (metadata rates, text summary), both from the IOR 4 package.
A single process by default; np > 1 needs mpirun on the host."""

from __future__ import annotations

import re
from dataclasses import dataclass

from cprf_storage.model import Refused, Target, q
from cprf_storage.workloads.common import Result, Row, parse_json_block


@dataclass
class IorParams:
    block: str = "256m"
    transfer: str = "1m"
    np: int = 1
    odirect: bool = True  # keeps single-node reads out of the page cache
    file_per_proc: bool = True


def parse_ior(text: str) -> Result:
    d = parse_json_block(text)
    rows: list[Row] = []
    for s in d["summary"]:
        op = s["operation"]
        rows += [
            Row(f"ior_{op}_bw", s["bwMeanMIB"], "MiB/s"),
            Row(f"ior_{op}_iops", s["OPsMean"], "ops/s"),
        ]
    return Result(rows, {"workload": "ior", "ior_version": d.get("Version", "")})


SUMMARY = re.compile(r"^\s+(\S.*?)\s{2,}([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s*$")


def parse_mdtest(text: str) -> Result:
    rows: list[Row] = []
    on = False
    for line in text.splitlines():
        if line.startswith("SUMMARY rate"):
            on = True
        elif on and (m := SUMMARY.match(line)):
            op = re.sub(r"\W+", "_", m.group(1).strip().lower())
            rows.append(Row(f"mdtest_{op}_ops", float(m.group(4)), "ops/s"))
        elif on and rows and not line.strip():
            break
    if not rows:
        raise RuntimeError("no mdtest summary in the output")
    ver = re.search(r"mdtest-([\d.]+)", text)
    return Result(rows, {"workload": "mdtest", "mdtest_version": ver.group(1) if ver else ""})


def _mpi(np: int, mpirun: str) -> str:
    return f"{q(mpirun)} --allow-run-as-root -np {np} " if np > 1 else ""


def run_ior(t: Target, ior: str, p: IorParams, mpirun: str = "mpirun") -> Result:
    if not t.path:
        raise Refused(f"target {t.name} has no directory")
    f = f"{t.path}/ior.dat"
    t.journal.undo(f"rm -f {q(f)} {q(f)}.*")
    cmd = (
        f"{_mpi(p.np, mpirun)}{q(ior)} -a POSIX -w -r -e -b {q(p.block)} -t {q(p.transfer)} -o {q(f)} "
        f"{'-F ' if p.file_per_proc else ''}{'--posix.odirect ' if p.odirect else ''}-O summaryFormat=JSON 2>/dev/null"
    )
    res = parse_ior(t.host.run(cmd).out)
    res.extra |= {"ior_block": p.block, "ior_transfer": p.transfer, "ior_np": p.np, "ior_odirect": p.odirect}
    return res


def run_mdtest(t: Target, mdtest: str, items: int = 1000, np: int = 1, mpirun: str = "mpirun") -> Result:
    if not t.path:
        raise Refused(f"target {t.name} has no directory")
    d = f"{t.path}/mdtest"
    t.journal.step(f"mkdir {q(d)}", f"rm -rf --one-file-system {q(d)}")
    res = parse_mdtest(t.host.run(f"{_mpi(np, mpirun)}{q(mdtest)} -n {items} -d {q(d)} -u -F -y 2>&1").out)
    res.extra |= {"mdtest_items": items, "mdtest_np": np}
    return res

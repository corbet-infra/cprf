# SPDX-License-Identifier: LGPL-3.0-or-later
"""Remote execution. Own part: a thin wrapper, because testinfra exposes run() but no check/stdin/timeout contract."""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import Any

import testinfra


@dataclass
class Result:
    rc: int
    out: str
    err: str


class Host:
    """A target. 'spec' is any testinfra backend spec (ssh://, paramiko://, ansible://, local://, docker://, kubectl://)."""

    def __init__(self, name: str, spec: str, **kwargs: Any) -> None:
        self.name = name
        self.spec = spec
        self.cfg: dict[str, Any] = {}
        self._h = testinfra.get_host(spec, **kwargs)

    def run(self, cmd: str, check: bool = True) -> Result:
        r = self._h.run(cmd)
        res = Result(r.rc, r.stdout, r.stderr)
        if check and res.rc != 0:
            raise RuntimeError(f"{self.name}: '{cmd}' failed rc={res.rc}: {res.err.strip()[:300]}")
        return res

    def sh(self, cmd: str) -> str:
        return self.run(cmd).out.strip()

    def exists(self, path: str) -> bool:
        return self.run(f"test -e {shlex.quote(path)}", check=False).rc == 0

    def facts(self) -> dict[str, str]:
        """A small, stable description of the target; its hash goes into every sample."""
        return {
            "kernel": self.sh("uname -r"),
            "vcpu": self.sh("nproc"),
            "cpu": self.sh("awk -F': ' '/model name/{print $2; exit}' /proc/cpuinfo"),
            "virt": self.run("systemd-detect-virt", check=False).out.strip(),
            "mem_kb": self.sh("awk '/MemTotal/{print $2}' /proc/meminfo"),
        }


def open_host(name: str, spec: str, **kwargs: Any) -> Host:
    return Host(name, spec, **kwargs)
